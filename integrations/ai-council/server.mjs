#!/usr/bin/env node

import { spawn } from "node:child_process";
import { existsSync, statSync, mkdirSync, writeFileSync, renameSync } from "node:fs";
import { randomUUID } from "node:crypto";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const SERVER_NAME = "ai-council";
const SERVER_VERSION = "0.1.0";
const PROTOCOL_VERSION = "2025-03-26";
const MAX_OUTPUT_BYTES = 8 * 1024 * 1024;
const DEFAULT_TIMEOUT_SECONDS = 900;

const scriptDirectory = dirname(fileURLToPath(import.meta.url));
const pluginDirectory = resolve(scriptDirectory, "..");
const sourceApplication = resolve(scriptDirectory, "..", "..");
// shortcut: installed plugin copies use D:\AI委员会; update discovery if the app moves.
const applicationDirectory = existsSync(join(sourceApplication, "core", "adapters.py"))
  ? sourceApplication : "D:\\AI委员会";

function discoverDsh() {
  const executableCandidates = [
    process.env.DSH_DESKTOP_EXE,
    "D:\\DeepSeekHarness\\DSH Desktop\\DSH Desktop.exe",
  ].filter(Boolean);

  for (const executable of executableCandidates) {
    if (!existsSync(executable)) continue;
    const cli = process.env.DSH_DESKTOP_CLI || join(dirname(executable), "resources", "app", "lib", "desktop-cli.js");
    if (existsSync(cli)) return { executable, cli };
  }

  return {
    executable: executableCandidates[0] || null,
    cli: process.env.DSH_DESKTOP_CLI || null,
  };
}

function toolDefinitions() {
  const tools = [
    {
      name: "dsh_status",
      description: "Check whether the local DSH Desktop headless runner is available. This does not call a model.",
      inputSchema: { type: "object", properties: {}, additionalProperties: false },
      annotations: {
        title: "Check DSH status",
        readOnlyHint: true,
        destructiveHint: false,
        openWorldHint: false,
      },
    },
    {
      name: "consult_dsh",
      description: "Synchronous compatibility tool: waits for a final read-only advisory opinion. Prefer start_dsh and get_dsh_job for reviews to avoid holding a long MCP connection. Provide only bounded context without secrets.",
      inputSchema: {
        type: "object",
        properties: {
          prompt: {
            type: "string",
            minLength: 1,
            description: "The specific question or review task for DSH.",
          },
          context: {
            type: "string",
            description: "Optional excerpts, diff, requirements, or facts DSH should consider. Do not include secrets.",
          },
          project_path: {
            type: "string",
            description: "Optional project path for the AI Council history entry; it does not grant DSH file access.",
          },
          session_id: {
            type: "string",
            minLength: 1,
            description: "Optional session ID returned by an earlier call, used for one follow-up turn.",
          },
          timeout_seconds: {
            type: "integer",
            minimum: 10,
            maximum: 1800,
            default: DEFAULT_TIMEOUT_SECONDS,
            description: "Execution budget in seconds. Omit to use 900 seconds. Complex code reviews with high reasoning can exceed 300 seconds; prefer 900, or up to 1800 for large reviews. A timeout discards the unfinished answer; do not automatically repeat the same request.",
          },
        },
        required: ["prompt"],
        additionalProperties: false,
      },
      annotations: {
        title: "Consult DeepSeek Harness",
        readOnlyHint: true,
        destructiveHint: false,
        openWorldHint: true,
      },
    },
  ];
  tools.push({
    ...tools[1], name: "start_dsh",
    description: "Start a background read-only DSH consultation and return its taskId promptly. It survives MCP disconnection. Generate a request_id once per intended consultation and reuse it after a lost response; identical retries return the existing task without a new model call. Use get_dsh_job to wait for the answer, not consult_dsh or a new request_id.",
    inputSchema: { ...tools[1].inputSchema,
      properties: { ...tools[1].inputSchema.properties,
        request_id: { type: "string", minLength: 1, maxLength: 128,
          description: "Stable caller-generated identifier (for example a UUID). Reuse exactly this ID and inputs when recovering a lost submission response." } },
      required: ["prompt", "request_id"] },
    annotations: { ...tools[1].annotations, title: "Start background DSH consultation" },
  });
  for (const [name, description] of [
    ["get_dsh_job", "Read a background task's status, worker liveness, last output time and final answer. Heartbeats prove worker liveness only, not model progress. Reuse the taskId across MCP restarts. Poll at reasonable intervals (10–30 seconds); this never starts a model call."],
    ["cancel_dsh_job", "Request cancellation of a queued or running background consultation. Cancellation is cooperative; query get_dsh_job until status is cancelled or another final state. Does not kill unrelated processes."],
  ]) {
    tools.push({ name, description,
      inputSchema: { type: "object", properties: { task_id: { type: "string", pattern: "^mcp-job-[0-9a-f]{64}$" } },
        required: ["task_id"], additionalProperties: false },
      annotations: { readOnlyHint: name === "get_dsh_job", destructiveHint: false, openWorldHint: false } });
  }
  return tools;
}

function textResult(value, isError = false) {
  const text = typeof value === "string" ? value : JSON.stringify(value, null, 2);
  return {
    content: [{ type: "text", text }],
    ...(typeof value === "object" && value !== null ? { structuredContent: value } : {}),
    ...(isError ? { isError: true } : {}),
  };
}

function buildTask(prompt, context) {
  const parts = [
    "You are an advisory agent in an AI project council.",
    "Do not modify files, run shell commands, or invoke tools. Analyze only the text supplied in this request.",
    "Give a concise, independent opinion. State uncertainties and challenge weak assumptions.",
    "Prioritize actionable findings with file/line evidence from the supplied text. Avoid restating the context or reproducing code; report remaining coverage limits briefly.",
    "",
    "REQUEST:",
    prompt.trim(),
  ];

  if (typeof context === "string" && context.trim()) {
    parts.push("", "CONTEXT:", context.trim());
  }

  return parts.join("\n");
}

async function runDsh(argumentsObject, control) {
  const { executable, cli } = discoverDsh();
  if (!executable || !cli || !existsSync(executable) || !existsSync(cli)) {
    throw new Error("DSH Desktop CLI was not found. Set DSH_DESKTOP_EXE and DSH_DESKTOP_CLI if it is installed elsewhere.");
  }
  if (!existsSync(pluginDirectory) || !statSync(pluginDirectory).isDirectory()) {
    throw new Error("AI Council plugin directory is unavailable.");
  }

  const prompt = argumentsObject?.prompt;
  if (typeof prompt !== "string" || !prompt.trim()) throw new Error("prompt must be a non-empty string");

  const timeoutSeconds = Number.isInteger(argumentsObject?.timeout_seconds)
    ? argumentsObject.timeout_seconds
    : DEFAULT_TIMEOUT_SECONDS;
  if (timeoutSeconds < 10 || timeoutSeconds > 1800) {
    throw new Error("timeout_seconds must be between 10 and 1800");
  }

  const runner = join(applicationDirectory, "integrations", "ai-council", "dsh_runner.py");
  if (!existsSync(runner)) throw new Error("AI Council Python runner was not found; update the application before using this bridge.");
  const request = {
    prompt: buildTask(prompt, argumentsObject?.context), timeoutSeconds,
    sessionId: typeof argumentsObject?.session_id === "string" && argumentsObject.session_id.trim()
      ? argumentsObject.session_id.trim() : null,
  };

  return await new Promise((resolvePromise, rejectPromise) => {
    const child = spawn("python", ["-X", "utf8", "-B", runner], {
      cwd: pluginDirectory,
      windowsHide: true,
      env: process.env,
      stdio: ["pipe", "pipe", "pipe"],
    });
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");

    let stdout = "";
    let stderr = "";
    let outputBytes = 0;
    let settled = false;

    const timer = setTimeout(() => {
      child.kill();
      finish(() => rejectPromise(new Error(`DSH timed out after ${timeoutSeconds} seconds`)));
    }, (timeoutSeconds + 5) * 1000);

    function finish(callback) {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (control) control.cancel = null;
      callback();
    }

    if (control) control.cancel = () => {
      child.kill();
      finish(() => rejectPromise(new Error("DSH consultation cancelled")));
    };

    function append(current, chunk) {
      outputBytes += Buffer.byteLength(chunk, "utf8");
      if (outputBytes > MAX_OUTPUT_BYTES) {
        child.kill();
        finish(() => rejectPromise(new Error("DSH output exceeded the 8 MiB safety limit")));
        return current;
      }
      return current + chunk;
    }

    child.stdout.on("data", (chunk) => { stdout = append(stdout, chunk); });
    child.stderr.on("data", (chunk) => { stderr = append(stderr, chunk); });
    child.on("error", (error) => finish(() => rejectPromise(error)));
    child.stdin.on("error", (error) => {
      child.kill();
      finish(() => rejectPromise(error));
    });
    child.stdin.end(JSON.stringify(request), "utf8");

    child.on("close", (code) => {
      finish(() => {
        let result;
        try { result = JSON.parse(stdout); }
        catch { rejectPromise(new Error(`AI Council runner returned invalid JSON: ${stderr.trim()}`)); return; }
        if (code !== 0 || typeof result?.answer !== "string" || !result.answer.trim()) {
          const diagnostic = stderr.trim() || result?.error || "DSH returned no valid final response";
          rejectPromise(new Error(`DSH failed with exit code ${String(code)}: ${diagnostic}`));
          return;
        }

        resolvePromise(result);
      });
    });
  });
}

function redact(text) {
  return String(text)
    .replace(/\bBearer\s+[^\s"']+/giu, "Bearer [REDACTED]")
    .replace(/\b(?:sk-|ghp_)[A-Za-z0-9_-]{8,}/gu, "[REDACTED]")
    .replace(/((?:API_KEY|AUTH_TOKEN|ACCESS_TOKEN|PASSWORD)["']?\s*[=:]\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;"']+)/giu, "$1[REDACTED]");
}

function writeJson(path, value) {
  const temporary = `${path}.${randomUUID()}.tmp`;
  writeFileSync(temporary, JSON.stringify(value, null, 2), "utf8");
  renameSync(temporary, path);
}

async function recordedConsultation(args, control) {
  if (typeof args.prompt !== "string" || !args.prompt.trim()) {
    return textResult({ error: "prompt must be a non-empty string" }, true);
  }
  const started = Date.now();
  const createdAt = new Date().toISOString();
  const runsRoot = process.env.AI_COUNCIL_RUNS_ROOT || "D:\\AI委员会\\runs";
  const directory = join(runsRoot, `${createdAt.replace(/[-:]/gu, "").replace(/\..*/u, "").replace("T", "-")}-mcp-${randomUUID().slice(0, 8)}`);
  const manifest = {
    version: 7, source: "mcp", tool: "consult_dsh", mode: "consultation", createdAt,
    project: typeof args.project_path === "string" ? args.project_path : "",
    status: "running", sessionId: args.session_id || null, stages: {},
    timeoutSeconds: Number.isInteger(args.timeout_seconds) ? args.timeout_seconds : DEFAULT_TIMEOUT_SECONDS,
  };
  try {
    mkdirSync(directory, { recursive: true });
    writeJson(join(directory, "manifest.json"), manifest);
    writeFileSync(join(directory, "goal.md"), redact(args.prompt), "utf8");
    writeFileSync(join(directory, "context.md"), redact(args.context || ""), "utf8");
  } catch {
    return textResult({ error: "AI Council history could not be created; consultation was not started." }, true);
  }
  let result;
  let failed = false;
  try {
    result = await runDsh(args, control);
    manifest.status = "completed";
    manifest.sessionId = result.sessionId;
    manifest.stages.consultation = {
      provider: "DSH", status: "completed", exitCode: 0,
      durationSeconds: (Date.now() - started) / 1000, usage: result.usage,
      model: result.model, modelSource: result.model ? "response" : "not_reported",
    };
  } catch (error) {
    failed = true;
    const message = redact(error instanceof Error ? error.message : String(error));
    manifest.status = control?.cancelled ? "cancelled" : message.includes("timed out") ? "timed_out" : "failed";
    manifest.error = message;
    manifest.stages.consultation = {
      provider: "DSH", status: manifest.status, exitCode: -1,
      durationSeconds: (Date.now() - started) / 1000, usage: null,
    };
    result = { error: message };
    if (manifest.status === "timed_out") {
      result.timeoutSeconds = manifest.timeoutSeconds;
      result.hint = "The unfinished answer was not saved. Narrow the review scope or use timeout_seconds=900 (up to 1800 for large reviews). Do not automatically retry the same request; it starts a new model call.";
    }
  }
  manifest.endedAt = new Date().toISOString();
  try {
    writeFileSync(join(directory, "answer.md"), redact(result.answer || result.error || ""), "utf8");
    writeJson(join(directory, "manifest.json"), manifest);
  } catch {
    result.historyError = "Consultation finished, but the history result could not be saved completely.";
  }
  return textResult({ ...result, runDirectory: directory }, failed);
}

async function callTool(name, args, control) {
  const jobCommands = { start_dsh: "start", get_dsh_job: "get", cancel_dsh_job: "cancel" };
  if (Object.hasOwn(jobCommands, name)) {
    const result = await runJobCommand(jobCommands[name], args || {});
    return textResult(result, Boolean(result.error));
  }
  if (name === "dsh_status") {
    const discovered = discoverDsh();
    const available = Boolean(
      discovered.executable
      && discovered.cli
      && existsSync(discovered.executable)
      && existsSync(discovered.cli),
    );
    return textResult({
      available,
      executable: discovered.executable,
      cli: discovered.cli,
      pluginDirectory,
      mode: "headless-json",
    });
  }

  if (name === "consult_dsh") {
    return await recordedConsultation(args || {}, control);
  }

  return textResult({ error: `Unknown tool: ${name}` }, true);
}

async function runJobCommand(command, args) {
  return await new Promise((resolvePromise, rejectPromise) => {
    const child = spawn("python", ["-X", "utf8", "-B", "-m", "core.council_jobs", command], {
      cwd: applicationDirectory, windowsHide: true, env: process.env, stdio: ["pipe", "pipe", "pipe"],
    });
    let output = "";
    let bytes = 0;
    const timer = setTimeout(() => {
      child.kill();
      rejectPromise(new Error("Background job command timed out. For submissions, reuse the same request_id to recover the task."));
    }, 10000);
    child.stdout.setEncoding("utf8");
    child.stdout.on("data", chunk => {
      bytes += Buffer.byteLength(chunk, "utf8");
      if (bytes > MAX_OUTPUT_BYTES) {
        child.kill();
        rejectPromise(new Error("Job response exceeded the 8 MiB safety limit"));
      } else output += chunk;
    });
    child.stderr.resume();
    child.on("error", rejectPromise);
    child.stdin.on("error", rejectPromise);
    child.on("close", code => {
      clearTimeout(timer);
      try {
        if (code !== 0) throw new Error("Background job command failed; reuse the same request_id to recover a submission.");
        resolvePromise(JSON.parse(output));
      } catch (error) { rejectPromise(error); }
    });
    child.stdin.end(JSON.stringify(args), "utf8");
  });
}

async function handleRequest(message, control) {
  if (!message || message.jsonrpc !== "2.0") return null;
  if (message.method === "notifications/initialized" || message.method === "notifications/cancelled") return null;
  if (message.id === undefined) return null;

  try {
    if (control?.cancelled) {
      return { jsonrpc: "2.0", id: message.id,
        result: textResult({ error: "DSH consultation cancelled" }, true) };
    }
    let result;
    switch (message.method) {
      case "initialize":
        result = {
          protocolVersion: message.params?.protocolVersion || PROTOCOL_VERSION,
          capabilities: { tools: { listChanged: false } },
          serverInfo: { name: SERVER_NAME, version: SERVER_VERSION },
        };
        break;
      case "ping":
        result = {};
        break;
      case "tools/list":
        result = { tools: toolDefinitions() };
        break;
      case "tools/call":
        result = await callTool(message.params?.name, message.params?.arguments, control);
        break;
      default:
        return {
          jsonrpc: "2.0",
          id: message.id,
          error: { code: -32601, message: `Method not found: ${message.method}` },
        };
    }
    return { jsonrpc: "2.0", id: message.id, result };
  } catch (error) {
    return {
      jsonrpc: "2.0",
      id: message.id,
      error: { code: -32603, message: error instanceof Error ? error.message : String(error) },
    };
  }
}

let buffer = "";
let processing = Promise.resolve();
const shortRequests = new Set();
const requests = new Map();
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => {
  buffer += chunk;
  const lines = buffer.split(/\r?\n/u);
  buffer = lines.pop() || "";
  for (const line of lines) {
    if (!line.trim()) continue;
    let message;
    try { message = JSON.parse(line); }
    catch (error) {
      process.stderr.write(`ai-council: invalid request: ${error.message}\n`);
      continue;
    }
    if (message?.jsonrpc === "2.0" && message.method === "notifications/cancelled") {
      const control = requests.get(message.params?.requestId);
      if (control) {
        control.cancelled = true;
        control.cancel?.();
      }
      continue;
    }
    const control = { cancelled: false, cancel: null };
    if (message?.id !== undefined) requests.set(message.id, control);
    const execute = async () => {
      try {
        const response = await handleRequest(message, control);
        if (response) process.stdout.write(`${JSON.stringify(response)}\n`);
      } catch (error) {
        process.stderr.write(`ai-council: invalid request: ${error instanceof Error ? error.message : String(error)}\n`);
      } finally {
        if (requests.get(message?.id) === control) requests.delete(message.id);
      }
    };
    const shortRequest = ["initialize", "ping", "tools/list"].includes(message?.method)
      || (message?.method === "tools/call"
        && ["start_dsh", "get_dsh_job", "cancel_dsh_job", "dsh_status"].includes(message.params?.name));
    if (shortRequest) {
      const pending = Promise.resolve().then(execute);
      shortRequests.add(pending);
      pending.finally(() => shortRequests.delete(pending));
    } else processing = processing.then(execute);
  }
});

process.stdin.on("end", () => {
  Promise.all([processing, ...shortRequests]).finally(() => process.exit(0));
});

process.on("uncaughtException", (error) => {
  process.stderr.write(`ai-council: ${error.stack || error.message}\n`);
  process.exit(1);
});
