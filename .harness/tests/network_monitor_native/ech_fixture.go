// A credential-free, local-only TLS/ECH fixture. Build with the pinned Go 1.26.5
// toolchain; only the standard library is used. Private keys stay in server memory.
package main

import (
	"bufio"
	"bytes"
	"crypto/ecdh"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"math/big"
	"net"
	"net/http"
	"os"
	"runtime"
	"strconv"
	"strings"
	"time"
)

const innerName = "inner.ech.fixture.test"
const outerName = "outer.ech.fixture.test"
const payload = "awoki-ech-encrypted-body\n"

type publicMaterial struct {
	CertificatePEM []byte `json:"certificate_pem"`
	ConfigList     []byte `json:"ech_config_list"`
}

type fixtureMaterial struct {
	public publicMaterial
	tls    *tls.Config
}

func vector16(b []byte) []byte {
	return append(binary.BigEndian.AppendUint16(nil, uint16(len(b))), b...)
}

func newMaterial() (*fixtureMaterial, error) {
	certKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, err
	}
	template := &x509.Certificate{
		SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "Awoki local ECH fixture"},
		DNSNames: []string{innerName, outerName}, NotBefore: time.Now().Add(-time.Hour),
		NotAfter: time.Now().Add(24 * time.Hour), IsCA: true, BasicConstraintsValid: true,
		KeyUsage:    x509.KeyUsageDigitalSignature | x509.KeyUsageCertSign,
		ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	}
	der, err := x509.CreateCertificate(rand.Reader, template, template, &certKey.PublicKey, certKey)
	if err != nil {
		return nil, err
	}
	echKey, err := ecdh.X25519().GenerateKey(rand.Reader)
	if err != nil {
		return nil, err
	}
	// ECHConfigContents: id, X25519 KEM, public key, HKDF-SHA256/AES-128-GCM,
	// maximum name length, public name, and an empty extension vector.
	contents := []byte{1, 0, 0x20}
	contents = append(contents, vector16(echKey.PublicKey().Bytes())...)
	contents = append(contents, vector16([]byte{0, 1, 0, 1})...)
	contents = append(contents, 64, byte(len(outerName)))
	contents = append(contents, outerName...)
	contents = append(contents, 0, 0)
	config := append([]byte{0xfe, 0x0d}, vector16(contents)...)
	return &fixtureMaterial{
		public: publicMaterial{pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}), vector16(config)},
		tls: &tls.Config{
			MinVersion:   tls.VersionTLS13,
			Certificates: []tls.Certificate{{Certificate: [][]byte{der}, PrivateKey: certKey}},
			EncryptedClientHelloKeys: []tls.EncryptedClientHelloKey{{
				Config: config, PrivateKey: echKey.Bytes(), SendAsRetry: true,
			}},
		},
	}, nil
}

type serverObservation struct {
	ECHAccepted bool   `json:"ech_accepted"`
	ServerName  string `json:"server_name"`
	PayloadHash string `json:"payload_sha256"`
	TLSVersion  uint16 `json:"tls_version"`
}

func startServers(addresses []string, material *fixtureMaterial) ([]net.Listener, []*http.Server, error) {
	listeners := []net.Listener{}
	servers := []*http.Server{}
	cleanup := func() {
		for _, listener := range listeners {
			listener.Close()
		}
	}
	for _, address := range addresses {
		listener, err := net.Listen("tcp", address)
		if err != nil {
			cleanup()
			return nil, nil, err
		}
		listeners = append(listeners, listener)
	}
	for _, listener := range listeners {
		server := &http.Server{
			TLSConfig: material.tls.Clone(), ReadHeaderTimeout: 5 * time.Second,
			ReadTimeout: 10 * time.Second, WriteTimeout: 10 * time.Second,
			IdleTimeout: 5 * time.Second, ErrorLog: log.New(io.Discard, "", 0),
			Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, err := io.ReadAll(io.LimitReader(r.Body, 4097))
				if err != nil || len(body) > 4096 || r.TLS == nil || r.URL.Path != "/probe" {
					http.Error(w, "invalid fixture request", http.StatusBadRequest)
					return
				}
				hash := sha256.Sum256(body)
				w.Header().Set("Content-Type", "application/json")
				json.NewEncoder(w).Encode(serverObservation{
					ECHAccepted: r.TLS.ECHAccepted, ServerName: r.TLS.ServerName,
					PayloadHash: hex.EncodeToString(hash[:]), TLSVersion: r.TLS.Version,
				})
			}),
		}
		servers = append(servers, server)
		go server.ServeTLS(listener, "", "")
	}
	return listeners, servers, nil
}

// recordConn observes only this synthetic client's first outgoing ClientHello.
// Fragmentation creates genuine separate TLS records, not merely TCP writes.
// This exists only in the test fixture; the network monitor does no TLS parsing.
type recordConn struct {
	net.Conn
	fragment bool
	hello    []byte
	records  int
}

func writeAll(conn net.Conn, b []byte) error {
	for len(b) > 0 {
		n, err := conn.Write(b)
		if err != nil {
			return err
		}
		if n == 0 {
			return io.ErrShortWrite
		}
		b = b[n:]
	}
	return nil
}

func (c *recordConn) Write(p []byte) (int, error) {
	if c.hello != nil {
		return c.Conn.Write(p)
	}
	if len(p) < 9 || p[0] != 22 || p[5] != 1 {
		return 0, errors.New("expected first TLS write to contain ClientHello")
	}
	length := int(binary.BigEndian.Uint16(p[3:5]))
	if length < 4 || 5+length > len(p) {
		return 0, errors.New("incomplete first ClientHello TLS record")
	}
	c.hello = append([]byte(nil), p[5:5+length]...)
	if !c.fragment {
		c.records = 1
		return c.Conn.Write(p)
	}
	remaining := p[5 : 5+length]
	for len(remaining) > 0 {
		size := min(23, len(remaining))
		header := append([]byte(nil), p[:3]...)
		header = binary.BigEndian.AppendUint16(header, uint16(size))
		if err := writeAll(c.Conn, append(header, remaining[:size]...)); err != nil {
			return 0, err
		}
		remaining = remaining[size:]
		c.records++
	}
	if err := writeAll(c.Conn, p[5+length:]); err != nil {
		return 0, err
	}
	return len(p), nil
}

type connection struct {
	Test            string `json:"test"`
	SourceIP        string `json:"source_ip"`
	SourcePort      int    `json:"source_port"`
	DestinationIP   string `json:"destination_ip"`
	DestinationPort int    `json:"destination_port"`
	Protocol        string `json:"protocol"`
	Family          string `json:"family"`
}

type check struct {
	Name     string         `json:"name"`
	Status   string         `json:"status"`
	Details  map[string]any `json:"details,omitempty"`
	Error    string         `json:"error,omitempty"`
	Duration float64        `json:"duration_seconds"`
}

type report struct {
	Toolchain   string       `json:"toolchain"`
	Checks      []check      `json:"checks"`
	Connections []connection `json:"connections"`
}

func (r *report) attempt(address, name string, material publicMaterial, configList []byte, fragment bool) (map[string]any, []byte, error) {
	host, portString, err := net.SplitHostPort(address)
	if err != nil {
		return nil, nil, err
	}
	ip := net.ParseIP(host)
	if ip == nil || (!ip.IsPrivate() && !ip.IsLoopback()) {
		return nil, nil, errors.New("fixture accepts numeric private or loopback destinations only")
	}
	port, err := strconv.Atoi(portString)
	if err != nil || port < 1 || port > 65535 {
		return nil, nil, errors.New("invalid fixture destination port")
	}
	conn, err := net.DialTimeout("tcp", address, 5*time.Second)
	if err != nil {
		return nil, nil, err
	}
	defer conn.Close()
	conn.SetDeadline(time.Now().Add(8 * time.Second))
	local := conn.LocalAddr().(*net.TCPAddr)
	family := "ipv6"
	if ip.To4() != nil {
		family = "ipv4"
	}
	r.Connections = append(r.Connections, connection{
		Test: name, SourceIP: local.IP.String(), SourcePort: local.Port,
		DestinationIP: host, DestinationPort: port, Protocol: "tcp", Family: family,
	})
	roots := x509.NewCertPool()
	if !roots.AppendCertsFromPEM(material.CertificatePEM) {
		return nil, nil, errors.New("fixture certificate is invalid")
	}
	wire := &recordConn{Conn: conn, fragment: fragment}
	client := tls.Client(wire, &tls.Config{
		RootCAs: roots, ServerName: innerName, MinVersion: tls.VersionTLS13,
		EncryptedClientHelloConfigList: configList,
	})
	err = client.Handshake()
	details := map[string]any{
		"client_ech_accepted":  client.ConnectionState().ECHAccepted,
		"client_hello_records": wire.records,
		"outer_name_visible":   bytes.Contains(wire.hello, []byte(outerName)),
		"inner_name_visible":   bytes.Contains(wire.hello, []byte(innerName)),
	}
	if configList != nil && (!bytes.Contains(wire.hello, []byte(outerName)) || bytes.Contains(wire.hello, []byte(innerName))) {
		return details, nil, errors.New("ECH ClientHello did not hide the inner name")
	}
	if fragment && wire.records < 2 {
		return details, nil, errors.New("ClientHello was not split across TLS records")
	}
	if err != nil {
		var rejection *tls.ECHRejectionError
		if errors.As(err, &rejection) {
			details["rejection_type"] = "ECHRejectionError"
			details["retry_config_bytes"] = len(rejection.RetryConfigList)
			details["application_data_sent"] = false
			return details, rejection.RetryConfigList, err
		}
		return details, nil, err
	}
	defer client.Close()
	request, err := http.NewRequest("POST", "https://"+innerName+"/probe", strings.NewReader(payload))
	if err != nil {
		return details, nil, err
	}
	request.Close = true
	if err := request.Write(client); err != nil {
		return details, nil, err
	}
	response, err := http.ReadResponse(bufio.NewReader(client), request)
	if err != nil {
		return details, nil, err
	}
	defer response.Body.Close()
	responseBody, err := io.ReadAll(io.LimitReader(response.Body, 4097))
	if err != nil {
		return details, nil, err
	}
	if len(responseBody) > 4096 {
		return details, nil, errors.New("oversized fixture response")
	}
	var observation serverObservation
	if err := json.Unmarshal(responseBody, &observation); err != nil {
		return details, nil, err
	}
	wantHash := sha256.Sum256([]byte(payload))
	wantECH := configList != nil
	if response.StatusCode != 200 || observation.ECHAccepted != wantECH || client.ConnectionState().ECHAccepted != wantECH ||
		observation.ServerName != innerName || observation.PayloadHash != hex.EncodeToString(wantHash[:]) || observation.TLSVersion != tls.VersionTLS13 || len(client.ConnectionState().VerifiedChains) == 0 {
		return details, nil, fmt.Errorf("TLS/ECH endpoint evidence disagrees: %+v status=%d", observation, response.StatusCode)
	}
	details["server_ech_accepted"] = observation.ECHAccepted
	details["server_saw_inner_name"] = observation.ServerName == innerName
	details["payload_verified"] = true
	details["peer_certificate_verified"] = true
	details["tls_version"] = "TLS 1.3"
	return details, nil, nil
}

func probe(address string, material publicMaterial) report {
	r := report{Toolchain: runtime.Version(), Checks: []check{}, Connections: []connection{}}
	run := func(name string, operation func() (map[string]any, error)) {
		start := time.Now()
		details, err := operation()
		result := check{Name: name, Status: "passed", Details: details, Duration: time.Since(start).Seconds()}
		if err != nil {
			result.Status, result.Error = "failed", err.Error()
		}
		r.Checks = append(r.Checks, result)
	}
	for _, test := range []struct {
		name            string
		fragment, plain bool
	}{
		{"ech_accepted", false, false}, {"ech_fragmented_accepted", true, false}, {"tls_without_ech", false, true},
	} {
		run(test.name, func() (map[string]any, error) {
			config := material.ConfigList
			if test.plain {
				config = nil
			}
			details, _, err := r.attempt(address, test.name, material, config, test.fragment)
			return details, err
		})
	}
	// A wrong config ID preserves a well-formed ECH offer but makes the server
	// reject it and send its real retry configuration. No insecure retry occurs.
	wrongConfig := append([]byte(nil), material.ConfigList...)
	run("ech_rejected_without_downgrade", func() (map[string]any, error) {
		if len(wrongConfig) < 7 {
			return nil, errors.New("short ECH configuration")
		}
		wrongConfig[6] ^= 0xff
		details, retry, err := r.attempt(address, "ech_rejected_without_downgrade", material, wrongConfig, false)
		var rejection *tls.ECHRejectionError
		if !errors.As(err, &rejection) || len(retry) == 0 {
			return details, fmt.Errorf("expected authenticated ECH rejection with retry configs, got %v", err)
		}
		return details, nil
	})
	run("ech_explicit_retry_accepted", func() (map[string]any, error) {
		details, retry, err := r.attempt(address, "ech_retry_initial_rejection", material, wrongConfig, false)
		var rejection *tls.ECHRejectionError
		if !errors.As(err, &rejection) || len(retry) == 0 {
			return details, fmt.Errorf("expected retry configuration, got %v", err)
		}
		accepted, _, err := r.attempt(address, "ech_explicit_retry_accepted", material, retry, false)
		if accepted != nil {
			accepted["used_server_retry_config"] = true
		}
		return accepted, err
	})
	return r
}

func main() {
	if err := mainErr(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func mainErr() error {
	if len(os.Args) < 2 {
		return errors.New("usage: ech-fixture serve|probe|selftest [flags]")
	}
	flags := flag.NewFlagSet(os.Args[1], flag.ContinueOnError)
	publicPath := flags.String("public", "/tmp/ech-public.json", "public certificate/config file; contains no private key")
	listen := flags.String("listen", ":443,:8443", "comma-separated server listen addresses")
	address := flags.String("address", "", "numeric private/loopback IP:port for probe")
	if err := flags.Parse(os.Args[2:]); err != nil {
		return err
	}
	var result report
	switch os.Args[1] {
	case "serve", "selftest":
		material, err := newMaterial()
		if err != nil {
			return err
		}
		addresses := strings.Split(*listen, ",")
		if os.Args[1] == "selftest" {
			addresses = []string{"127.0.0.1:0", "[::1]:0"}
		}
		listeners, servers, err := startServers(addresses, material)
		if err != nil {
			return err
		}
		defer func() {
			for _, server := range servers {
				server.Close()
			}
		}()
		if os.Args[1] == "serve" {
			data, err := json.Marshal(material.public)
			if err != nil {
				return err
			}
			if err := os.WriteFile(*publicPath, append(data, '\n'), 0644); err != nil {
				return err
			}
			json.NewEncoder(os.Stdout).Encode(map[string]any{"status": "ready", "toolchain": runtime.Version(), "listen": addresses})
			select {}
		}
		result = report{Toolchain: runtime.Version()}
		for _, listener := range listeners {
			part := probe(listener.Addr().String(), material.public)
			result.Checks = append(result.Checks, part.Checks...)
			result.Connections = append(result.Connections, part.Connections...)
		}
	case "probe":
		data, err := os.ReadFile(*publicPath)
		if err != nil {
			return err
		}
		var material publicMaterial
		if err := json.Unmarshal(data, &material); err != nil {
			return err
		}
		result = probe(*address, material)
	default:
		return errors.New("unknown fixture mode")
	}
	if err := json.NewEncoder(os.Stdout).Encode(result); err != nil {
		return err
	}
	for _, check := range result.Checks {
		if check.Status != "passed" {
			return errors.New("one or more ECH fixture probes failed")
		}
	}
	return nil
}
