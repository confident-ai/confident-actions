// Runs the app in confident_eval.ts for runner.py. The two talk over a local
// socket, one JSON message per line, which leaves stdout to the app's own logs.
import { randomUUID } from "node:crypto";
import { connect } from "node:net";
import { createInterface } from "node:readline";
import { pathToFileURL } from "node:url";

const socket = connect(Number(process.env.CONFIDENT_RUN_PORT), "127.0.0.1");
const send = (message) => socket.write(JSON.stringify(message) + "\n");
socket.on("error", () => process.exit(1));
// runner.py has finished.
socket.on("close", () => process.exit(0));

async function loadRun(entrypoint) {
  const loaded = await import(pathToFileURL(entrypoint).href);
  // A CommonJS file has everything it exports under `default` as well.
  const run = loaded.run ?? loaded.default?.run;
  if (typeof run !== "function")
    throw new Error("it doesn't export a function named run");
  return run;
}

/** Whether `run` can take the conversation, its second argument. */
function takesConversation(run) {
  if (run.length > 1) return true;
  // `length` leaves out arguments with a default, so look for a second one.
  const source = Function.prototype.toString.call(run);
  const start = source.indexOf("(");
  const arrow = source.indexOf("=>");
  if (start === -1 || (arrow !== -1 && arrow < start)) return false;
  // One that passes on whatever it's given, such as what deepeval's observe()
  // returns, so nothing says that the app can't take it.
  if (source.slice(start + 1).trimStart().startsWith("...")) return true;
  let depth = 0;
  for (const character of source.slice(start)) {
    if ("([{".includes(character)) depth++;
    else if (")]}".includes(character) && --depth === 0) return false;
    else if (character === "," && depth === 1) return true;
  }
  return false;
}

const isTurn = (reply) =>
  typeof reply === "object" &&
  reply !== null &&
  "role" in reply &&
  "content" in reply;

/** An entry can be an object that names its source, as deepeval writes it. */
function readContext(entry) {
  if (typeof entry !== "object" || entry === null) return String(entry);
  const { source, context } = entry;
  if (typeof context !== "string") return JSON.stringify(entry);
  return typeof source === "string" ? `${source}: ${context}` : context;
}

function readReply(reply, isConversation) {
  if (typeof reply === "string") return { content: reply };
  if (isTurn(reply)) {
    const { role, content, metadata, retrievalContext, toolsCalled } = reply;
    return {
      role,
      content,
      metadata,
      retrievalContext: retrievalContext?.map(readContext),
      toolsCalled,
    };
  }
  if (isConversation)
    throw new Error(
      `run() must return your app's reply as a string or a deepeval Turn, not ${typeof reply}`,
    );
  if (reply === undefined || reply === null)
    throw new Error("run() returned nothing. Return your app's output");
  return {
    content: typeof reply === "object" ? JSON.stringify(reply) : String(reply),
  };
}

async function answer(run, { id, input, turns, threadId }) {
  try {
    // An attack or a single-turn golden is a conversation of one message.
    const conversation = {
      turns: turns ?? [{ role: "user", content: input }],
      threadId: threadId ?? randomUUID(),
    };
    const reply = readReply(
      await run(input, conversation),
      turns !== undefined,
    );
    send({ id, reply });
  } catch (error) {
    console.error(error);
    send({ id, error: error?.message || String(error) });
  }
}

const token = process.env.CONFIDENT_RUN_TOKEN;
try {
  const run = await loadRun(process.argv[2]);
  send({ token, takesConversation: takesConversation(run) });
  for await (const line of createInterface({ input: socket }))
    void answer(run, JSON.parse(line));
} catch (error) {
  console.error(error);
  send({ token, error: error?.message || String(error) });
}
