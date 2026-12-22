// Runs the shared pre-tool hook (spsheet_core.guard) before each OpenCode tool call.
import { spawn } from "node:child_process"

const COMMAND = ["uv", "run", "--locked", "--no-sync", "python", "-I", "-m", "spsheet_core.guard", "--agy"]
// These name no local file or command. Tools that execute or a subagent starts arrive here on their own.
const SKIPPED = new Set(["execute", "search", "question", "skill", "subagent", "webfetch", "websearch"])
const FAILED = "spsheet の実行前フックを起動できないため，実行を拒否しました．この操作を止め，ユーザーに伝えてください．"

function guard(event, cwd) {
  return new Promise((resolve) => {
    const child = spawn(COMMAND[0], COMMAND.slice(1), { cwd, timeout: 60000, windowsHide: true })
    let output = ""
    child.stdout.setEncoding("utf8").on("data", (text) => (output += text))
    child.stderr.resume()
    child.stdin.on("error", () => {})
    child.on("error", () => resolve(FAILED))
    child.on("close", () => {
      try {
        const answer = JSON.parse(output)
        resolve(answer.decision === "allow" ? null : answer.reason || FAILED)
      } catch {
        resolve(FAILED)
      }
    })
    child.stdin.end(JSON.stringify(event))
  })
}

export default {
  id: "spsheet",
  setup: async (ctx) => {
    const cwd = ctx.location.directory
    await ctx.tool.hook("execute.before", async (event) => {
      if (!event.codemode && SKIPPED.has(event.tool)) return
      // Code mode reaches MCP tools as <server>_<tool>.
      const name = event.codemode ? `mcp_${event.tool}` : event.tool
      const reason = await guard({ tool_name: name, tool_input: event.input ?? {}, cwd }, cwd)
      if (reason) throw new Error(reason)
    })
  },
}
