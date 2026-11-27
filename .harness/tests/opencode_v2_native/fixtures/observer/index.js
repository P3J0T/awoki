// Fixture only: prove native V2 registration without supplying Awoki behavior.
export default {
  id: "awoki-e2e-observer",
  async setup(ctx) {
    await ctx.command.transform(editor => editor.add({
      name: "awoki-e2e-registration-probe", execute: async () => {},
    }))
  },
}
