// fs for VS Code: a thin client of your local fs agent (the same one the `fs` CLI and `fs daemon` run).
// Alerts as toasts + a status bar badge, a sidebar with your watches and recent alerts, and watch / ask / do.
// Every action also shows the same command for a terminal, so the CLI is never a mystery.
"use strict";
const vscode = require("vscode");
const { execFile } = require("child_process");
const os = require("os");
const path = require("path");

let auth = null;            // {url, sid, email, history}
let lastAlert = 0;          // newest alert id seen
let unread = 0;
let recent = [];            // newest first
const seenApprovals = new Set();
let lastCleanup = null;     // {flag, keep} for the PR
let status, out, timer, watchesTree, alertsTree;

// ---------------- talking to the agent ----------------

function fsPath() {
  const p = vscode.workspace.getConfiguration("fs").get("path") || "fs";
  return p.startsWith("~") ? path.join(os.homedir(), p.slice(1)) : p;
}

function whoami() {
  // the CLI knows where the agent is and holds your sign-in; ask it (falls back to ~/.local/bin/fs)
  const tries = [fsPath(), path.join(os.homedir(), ".local", "bin", "fs")];
  return new Promise((resolve) => {
    const next = (i) => {
      if (i >= tries.length) return resolve(null);
      execFile(tries[i], ["whoami", "--json"], { timeout: 15000 }, (err, stdout) => {
        try {
          const d = JSON.parse(String(stdout || "").trim().split("\n").pop());
          return resolve(d);
        } catch (_) {
          next(i + 1);
        }
      });
    };
    next(0);
  });
}

async function api(p, opts = {}) {
  if (!auth || !auth.signed_in) throw new Error("not signed in");
  const res = await fetch(auth.url + p, {
    ...opts,
    headers: { "content-type": "application/json", cookie: `sy_sid=${auth.sid}`, ...(opts.headers || {}) },
  });
  if (res.status === 401) {
    auth = null;
    throw new Error("Your fs sign-in ended. In a terminal: fs login");
  }
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`);
  return res.json();
}

async function connect() {
  auth = await whoami();
  if (!auth || !auth.signed_in) {
    setStatus("$(bell-slash) fs", (auth && auth.error) || "fs isn't reachable. In a terminal: fs daemon status, or fs login");
    return false;
  }
  await followRepoBinding();
  return true;
}

// A folder bound with the Flagsmith CLI (`flagsmith init` writes flagsmith.json): work in that project.
let boundTo = null;
async function followRepoBinding() {
  const folder = vscode.workspace.workspaceFolders && vscode.workspace.workspaceFolders[0];
  if (!folder) return;
  let b;
  try {
    b = JSON.parse(Buffer.from(await vscode.workspace.fs.readFile(vscode.Uri.joinPath(folder.uri, "flagsmith.json"))).toString("utf8"));
  } catch (_) { return; }
  const want = b && b.project;
  if (want === undefined || want === null || boundTo === String(want)) return;
  try {
    const d = await api("/api/projects");
    const asId = /^\d+$/.test(String(want)) ? Number(want) : null;
    const p = (d.projects || []).find((x) => (asId !== null ? x.project === asId : x.project_name.toLowerCase() === String(want).toLowerCase()));
    if (!p) {
      out.appendLine(`flagsmith.json names project ${JSON.stringify(want)}, which your Flagsmith account can't see; staying in your current project.`);
      return;
    }
    boundTo = String(want);
    if (p.project !== d.current) {
      await api("/api/project", { method: "POST", body: JSON.stringify({ project: p.project }) });
      const env = (p.environment_keys || {})[b.environment || ""];
      vscode.window.showInformationMessage(`fs: using project ${p.project_name} from this folder's flagsmith.json` + (env ? ` (environment ${env})` : ""));
    }
  } catch (_) { /* not fatal: stay in the current project */ }
}

// ---------------- alerts ----------------

function setStatus(text, tip) {
  status.text = text;
  status.tooltip = tip;
  status.show();
}

function refreshBadge() {
  setStatus(unread ? `$(bell-dot) ${unread}` : "$(bell)",
    `fs: ${unread ? unread + " new alert(s)" : "no new alerts"} (${auth ? auth.email : ""}). Click for recent alerts.\nIn a terminal: fs alerts --history`);
}

function link(a) {
  const base = auth && auth.history ? auth.history.split("&focus=")[0].split("#")[0] : "";
  return a ? `${base}&focus=${a.id}#a${a.id}` : base;
}

function diffOf(a) {
  return ((a.body && a.body.what) || []).filter((x) => !x.startsWith("(")).slice(0, 2).join(" · ");
}

async function poll(first = false) {
  if (!auth && !(await connect())) return;
  try {
    const d = await api(`/api/alerts?after=${lastAlert}&limit=50`);
    const fresh = d.alerts || [];
    if (fresh.length) {
      lastAlert = fresh[fresh.length - 1].id;
      recent = [...fresh.slice().reverse(), ...recent].slice(0, 50);
      if (!first) {
        unread += fresh.length;
        for (const a of fresh) toast(a);
      }
      alertsTree.fire();
    }
    const ap = await api("/api/approvals");
    for (const r of ap.approvals || []) {
      if (seenApprovals.has(r.id)) continue;
      seenApprovals.add(r.id);
      if (!first) approvalToast(r);
    }
    refreshBadge();
  } catch (e) {
    setStatus("$(bell-slash) fs", `${e.message}\nIn a terminal: fs daemon status`);
    auth = null;
  }
}

function toast(a) {
  const level = vscode.workspace.getConfiguration("fs").get("toasts");
  const rank = { info: 0, warn: 1, critical: 2 };
  if (level === "none" || (level === "warn" && rank[a.severity] < 1) || (level === "critical" && rank[a.severity] < 2)) return;
  const show = a.severity === "critical" ? vscode.window.showErrorMessage
    : a.severity === "warn" ? vscode.window.showWarningMessage : vscode.window.showInformationMessage;
  const d = diffOf(a);
  const fl = a.body && a.body.links && a.body.links.flagsmith;
  out.appendLine(`${new Date(a.created * 1000).toLocaleTimeString()}  ${a.title}${d ? "  [" + d + "]" : ""}`);
  out.appendLine(`    In a terminal: fs alerts --history`);
  const subj = (a.body && a.body.subject) || {};
  const flagActions = subj.type === "flag" && subj.name
    ? ["Clean up in code", subj.winner ? "Roll out winner" : "Archive in Flagsmith"] : [];
  show(`fs: ${a.title}${d ? " (" + d + ")" : ""}`, ...flagActions, "Show details", ...(fl ? ["Open in Flagsmith"] : []), "Terminal command")
    .then((pick) => {
      if (pick === "Clean up in code") vscode.commands.executeCommand("fs.cleanupFlag", subj);
      if (pick === "Archive in Flagsmith") run("do", `archive ${subj.name}`).catch((e) => vscode.window.showErrorMessage(`fs: ${e.message}`));
      if (pick === "Roll out winner") run("do", `set ${subj.name} to ${subj.winner} for everyone in ${subj.env}`).catch((e) => vscode.window.showErrorMessage(`fs: ${e.message}`));
      if (pick === "Show details") open(link(a));
      if (pick === "Open in Flagsmith") open(fl);
      if (pick === "Terminal command") copyCommand("fs alerts --history");
    });
}

async function approvalToast(r) {
  out.appendLine(`🙋 #${r.id} ${r.from} asks you to approve: ${r.summary}\n    In a terminal: fs approve ${r.id} · fs decline ${r.id}`);
  const pick = await vscode.window.showWarningMessage(`fs: ${r.from} asks you to approve #${r.id}: ${r.summary}`,
    { detail: [r.reason && `Reason: ${r.reason}`, ...(r.steps || [])].filter(Boolean).join("\n") || undefined }, "Approve", "Decline", "Terminal command");
  if (pick === "Terminal command") return copyCommand(`fs approve ${r.id}`);
  if (!pick) return;
  if (pick === "Approve" && r.permanent) {
    const typed = await vscode.window.showInputBox({ prompt: `This can't be undone. Type the flag name to confirm: ${r.flag}`,
      placeHolder: r.flag, ignoreFocusOut: true });
    if (typed !== r.flag) return vscode.window.showInformationMessage("Not confirmed: nothing changed.");
  }
  const note = pick === "Decline" ? (await vscode.window.showInputBox({ prompt: "A note for them (optional)" })) || "" : "";
  const res = await api(`/api/cards/${r.id}/decide`, { method: "POST", body: JSON.stringify({ approve: pick === "Approve", note }) });
  vscode.window.showInformationMessage(pick === "Approve"
    ? (res.ok === false ? `Approved #${r.id}, but Flagsmith refused it.` : `Approved #${r.id}: it ran with your access, for this card only.`)
    : `Declined #${r.id}. They've been told.`);
}

function open(url) {
  if (url) vscode.env.openExternal(vscode.Uri.parse(url));
}

function copyCommand(cmd) {
  vscode.env.clipboard.writeText(cmd);
  vscode.window.showInformationMessage(`Copied. Paste it in a terminal: ${cmd}`);
}

// ---------------- watch / ask / do (same agent, same verbs as the CLI) ----------------

async function say(text, mode) {
  if (!auth && !(await connect())) throw new Error("fs isn't reachable");
  const st = await api("/api/state?chat=self");
  const since = st.messages.length ? st.messages[st.messages.length - 1].id : 0;
  await api("/api/chats/self/send", { method: "POST", body: JSON.stringify({ text, mode }) });
  for (let i = 0; i < 400; i++) {
    await new Promise((r) => setTimeout(r, 700));
    const s = await api(`/api/state?chat=self&after=${since}`);
    if (!s.typing && s.messages.some((m) => m.role === "assistant" || m.role === "card")) return s;
  }
  throw new Error("no answer yet; it's still working (see the fs output)");
}

function terminal(mode, text) {
  const verb = mode ? `fs ${mode}` : "fs";
  return `${verb} "${text.replace(/"/g, '\\"')}"`;
}

async function run(mode, text) {
  const cmd = terminal(mode, text);
  out.appendLine(`\n› ${text}\n    Same in a terminal: ${cmd}`);
  out.show(true);
  const s = await vscode.window.withProgress(
    { location: vscode.ProgressLocation.Notification, title: `fs ${mode || ""}: ${text}`, cancellable: false },
    () => say(text, mode));
  const lines = [];
  for (const m of s.messages) {
    if (m.role === "assistant" && m.content) {
      const [body, opts] = m.content.split("\n⟨options:");
      lines.push(body);
      out.appendLine(`fs › ${body}` + (opts ? `\n     options: ${opts.replace("⟩", "").split("|").join(" · ")}` : ""));
      if (opts) await answerOptions(body, opts.replace("⟩", "").split("|"), mode);
    }
  }
  for (const m of s.messages) {
    const c = m.card && s.cards[String(m.card)];
    if (c && c.status === "proposed") await decide(c);
  }
  if (lines.length) {
    vscode.window.showInformationMessage(`fs: ${lines[lines.length - 1].split("\n")[0].slice(0, 200)}`, "Terminal command")
      .then((p) => p && copyCommand(cmd));
  }
  watchesTree.fire();
}

async function answerOptions(question, options, mode) {
  // the agent asked something ("for how long?", "which experiment?"): answer it here
  const pick = await vscode.window.showQuickPick(options, { placeHolder: question.split("\n")[0] });
  if (pick) await run(mode, pick);
}

async function decide(c) {
  const lines = (c.steps || c.lines || []).slice(0, 6).join("\n");
  if (c.can_apply) {
    const pick = await vscode.window.showWarningMessage(`fs card #${c.id}: ${c.summary}`, { modal: true, detail: lines || undefined },
      "Apply", "Cancel");
    const r = await api(`/api/cards/${c.id}/${pick === "Apply" ? "apply" : "cancel"}`, { method: "POST" });
    out.appendLine(pick === "Apply" ? `    applied card #${c.id}` : `    cancelled card #${c.id}: nothing changed`);
    return r;
  }
  if (c.can_send && c.candidates && c.candidates.length) {
    const who = c.candidates[0];
    const pick = await vscode.window.showWarningMessage(`fs card #${c.id}: ${c.summary}. You can't make this change yourself.`,
      { modal: true, detail: `Suggested approver: ${who.name} (${(who.why || []).slice(0, 2).join(", ")})` }, `Send to ${who.name.split(" ")[0]}`, "Cancel");
    if (pick && pick.startsWith("Send")) await api(`/api/cards/${c.id}/send`, { method: "POST", body: JSON.stringify({ approver: who.key, reason: "" }) });
    else await api(`/api/cards/${c.id}/cancel`, { method: "POST" });
  }
}

// ---------------- @fs in VS Code's chat (Copilot Chat): "@fs watch …", "@fs /do …" ----------------

const CHAT_VERBS = ["watch", "ask", "do", "schedule"];

async function chatHandler(request, context, stream, token) {
  const cmd = request.command || "";
  if (cmd === "watches") return chatWatches(stream);
  if (cmd === "approvals") return chatApprovals(stream);
  let text = request.prompt.trim();
  let mode = CHAT_VERBS.includes(cmd) ? cmd : "";
  if (!mode) {                                   // "@fs watch new_checkout in prod": the first word can be the verb
    const m = text.match(/^(watch|ask|do|schedule)\b[:\s]*/i);
    if (m && m[1].toLowerCase() !== "watch") { mode = m[1].toLowerCase(); text = text.slice(m[0].length); }
    else if (m) mode = "watch";                  // keep "watch" in the text: it reads naturally to the agent
  }
  if (!text) {
    stream.markdown("Tell me what to watch, ask or do in Flagsmith, e.g. `@fs watch tell me when an experiment has a winner`.");
    return {};
  }
  stream.progress("Asking your fs agent…");
  let s;
  try {
    s = await say(text, mode);
  } catch (e) {
    stream.markdown(`fs couldn't answer: ${e.message}`);
    return {};
  }
  if (token.isCancellationRequested) return {};
  const options = [];
  for (const m of s.messages) {
    if (m.role !== "assistant" || !m.content) continue;
    const [body, opts] = m.content.split("\n⟨options:");
    stream.markdown(body + "\n\n");
    if (opts) options.push(...opts.replace("⟩", "").split("|"));
  }
  for (const m of s.messages) {
    const c = m.card && s.cards[String(m.card)];
    if (!c || c.status !== "proposed") continue;
    const lines = (c.steps || c.lines || []).slice(0, 6);
    stream.markdown(`**Card #${c.id}**: ${c.summary}` + (lines.length ? "\n" + lines.map((l) => `- ${l}`).join("\n") : "") + "\n\n");
    if (c.can_apply) stream.button({ command: "fs.cardAction", title: "Apply", arguments: [c.id, "apply"] });
    if (c.can_send && c.candidates && c.candidates.length) {
      const who = c.candidates[0];
      stream.markdown(`You can't make this change yourself. Suggested approver: ${who.name} (${(who.why || []).slice(0, 2).join(", ")}).\n\n`);
      stream.button({ command: "fs.cardAction", title: `Send to ${who.name.split(" ")[0]}`, arguments: [c.id, "send", who.key] });
    }
    stream.button({ command: "fs.cardAction", title: "Cancel", arguments: [c.id, "cancel"] });
  }
  stream.markdown(`\n*Same in a terminal:* \`${terminal(mode, text)}\``);
  watchesTree.fire();
  return { metadata: { options, mode } };
}

async function chatWatches(stream) {
  if (!auth && !(await connect())) return stream.markdown("fs isn't reachable. In a terminal: `fs daemon status`, or `fs login`.");
  const d = await api("/api/watches");
  if (!d.watches.length) return stream.markdown("Nothing is being watched. Try `@fs watch tell me if anyone changes a flag in Production today`.");
  stream.markdown(d.watches.map((w) => `- **#${w.id}** ${w.describe}` + (w.until ? ` · ends ${w.until}` :" · until you stop it")).join("\n")
    + "\n\nStop one: `@fs stop watching #N`, or in a terminal `fs stop N`.");
}

async function chatApprovals(stream) {
  if (!auth && !(await connect())) return stream.markdown("fs isn't reachable. In a terminal: `fs daemon status`, or `fs login`.");
  const d = await api("/api/approvals");
  if (!d.approvals.length) return stream.markdown("Nothing is waiting for your approval.");
  for (const r of d.approvals) {
    stream.markdown(`**#${r.id}** from ${r.from}: ${r.summary}` + (r.reason ? ` (reason: ${r.reason})` : "")
      + (r.permanent ? "\n\n⚠️ Permanent delete: approve it in a terminal with `fs approve " + r.id + "`, which asks you to type the flag's name." : "") + "\n\n");
    if (!r.permanent) stream.button({ command: "fs.cardAction", title: `Approve #${r.id}`, arguments: [r.id, "approve"] });
    stream.button({ command: "fs.cardAction", title: `Decline #${r.id}`, arguments: [r.id, "decline"] });
  }
}

async function cardAction(id, action, approver) {
  const post = (p, body) => api(`/api/cards/${id}/${p}`, { method: "POST", body: JSON.stringify(body || {}) });
  if (action === "apply") await post("apply");
  else if (action === "cancel") await post("cancel");
  else if (action === "send") await post("send", { approver, reason: "" });
  else if (action === "approve" || action === "decline") await post("decide", { approve: action === "approve", note: "" });
  const done = { apply: "applied", cancel: "cancelled (nothing changed)", send: "sent for approval", approve: "approved", decline: "declined" }[action];
  vscode.window.showInformationMessage(`fs: card #${id} ${done}. The outcome arrives as an fs alert.`);
  watchesTree.fire();
}

function registerChat(context) {
  if (!vscode.chat || !vscode.chat.createChatParticipant) return;     // VS Code without the chat API
  const p = vscode.chat.createChatParticipant("fs.agent", chatHandler);
  p.iconPath = vscode.Uri.joinPath(context.extensionUri, "media", "bell.svg");
  p.followupProvider = {
    provideFollowups(result) {                   // the agent asked something ("for how long?"): one click answers it
      const md = (result && result.metadata) || {};
      return (md.options || []).map((o) => ({ prompt: o, label: o, command: md.mode || undefined }));
    },
  };
  context.subscriptions.push(p);
}

function flagUnderCursor() {
  const ed = vscode.window.activeTextEditor;
  if (!ed) return "";
  if (!ed.selection.isEmpty) return ed.document.getText(ed.selection).trim().replace(/^['"`]|['"`]$/g, "");
  const r = ed.document.getWordRangeAtPosition(ed.selection.active, /[A-Za-z0-9_.-]+/);
  return r ? ed.document.getText(r) : "";
}

// ---------------- code clean-up (no code transforms: your coding agent edits, you review) ----------------

const CODE_GLOB = "**/*.{py,js,jsx,ts,tsx,mjs,cjs,go,java,kt,rb,php,cs,swift,rs,dart,vue,svelte,yml,yaml,json,toml,env,properties}";
const SKIP_GLOB = "**/{node_modules,.git,.venv,venv,dist,build,out,.next,target,vendor,__pycache__}/**";

async function findUses(flag) {
  const files = await vscode.workspace.findFiles(CODE_GLOB, SKIP_GLOB, 4000);
  const re = new RegExp(`(^|[^A-Za-z0-9_])${flag.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}([^A-Za-z0-9_]|$)`);
  const uses = [];
  for (const f of files) {
    let text;
    try { text = Buffer.from(await vscode.workspace.fs.readFile(f)).toString("utf8"); } catch (_) { continue; }
    if (!text.includes(flag)) continue;
    text.split("\n").forEach((line, i) => { if (re.test(line)) uses.push({ uri: f, line: i, text: line.trim().slice(0, 160) }); });
  }
  return uses;
}

function brief(flag, state, uses, winner) {
  const prod = state.production;
  const p = state.envs[prod] || Object.values(state.envs)[0] || {};
  const keep = winner ? `the "${winner}" variation's code path (it won the experiment)`
    : p.enabled ? (p.value !== null && p.value !== undefined && p.value !== "" ? `the code path for value "${p.value}"` : "the code path taken when the flag is ON")
      : "the code path taken when the flag is OFF";
  const where = uses.map((u) => `- ${vscode.workspace.asRelativePath(u.uri)}:${u.line + 1}  ${u.text}`).join("\n");
  return [
    `Remove the feature flag \`${flag}\` from this codebase.`,
    `Live state from Flagsmith (via fs): in ${prod} it is ${p.enabled ? "ON" : "OFF"}` + (p.value ? ` with value "${p.value}"` : "")
      + (p.overrides && p.overrides.length ? `, with overrides for ${p.overrides.join(", ")}` : ", with no overrides") + ".",
    `Keep ${keep}, delete the other branch, the flag check itself, its default/fallback value, and test mocks or fixtures for it.`,
    `Don't change any other behaviour. Uses found:`, where || "- (none found by search; check dynamic flag names)",
    `When done, summarise the diff. The flag will be archived in Flagsmith only after this ships and apps stop reading it.`,
  ].join("\n");
}

async function cleanupFlag(arg) {
  const subj = arg && typeof arg === "object" ? arg : {};
  const flag = subj.name || (typeof arg === "string" ? arg : "") || flagUnderCursor() || (await vscode.window.showInputBox({ prompt: "Which flag?" }));
  if (!flag) return;
  const [state, uses] = await vscode.window.withProgress({ location: vscode.ProgressLocation.Notification, title: `fs: finding ${flag}…` },
    () => Promise.all([api(`/api/flag/${encodeURIComponent(flag)}`), findUses(flag)]));
  const text = brief(flag, state, uses, subj.winner);
  lastCleanup = { flag, winner: subj.winner || null };
  out.appendLine(`\n── Clean up ${flag}: ${uses.length} use(s) ──\n${text}\n    Same in a terminal: fs ask "where is ${flag} used and what is it set to?"`);
  out.show(true);
  const items = uses.map((u) => ({ label: `$(file-code) ${vscode.workspace.asRelativePath(u.uri)}:${u.line + 1}`, detail: u.text, u }));
  items.unshift({ label: "$(sparkle) Ask Copilot to remove it (brief from Flagsmith's live state)", go: "copilot" },
    { label: "$(copy) Copy the brief (for Claude Code or any coding agent)", go: "copy" });
  const pick = await vscode.window.showQuickPick(items, { placeHolder: `${flag}: ${uses.length} use(s) in this workspace`, matchOnDetail: true });
  if (!pick) return;
  if (pick.u) {
    const doc = await vscode.workspace.openTextDocument(pick.u.uri);
    const ed = await vscode.window.showTextDocument(doc);
    const pos = new vscode.Position(pick.u.line, 0);
    ed.selection = new vscode.Selection(pos, pos);
    ed.revealRange(new vscode.Range(pos, pos), vscode.TextEditorRevealType.InCenter);
    return;
  }
  if (pick.go === "copilot") {
    try {
      await vscode.commands.executeCommand("workbench.action.chat.open", { query: text });
    } catch (_) {
      await vscode.env.clipboard.writeText(text);
      vscode.window.showInformationMessage("Copilot Chat isn't available; the brief is on your clipboard.");
    }
  } else {
    await vscode.env.clipboard.writeText(text);
    vscode.window.showInformationMessage(`Brief copied. In a terminal: claude "$(pbpaste)"  (or paste into your coding agent)`);
  }
  vscode.window.showInformationMessage(`When the edit looks right: fs: Open PR for this clean-up.`, "Open PR").then((p) => p && openPR());
}

async function openPR() {
  const c = lastCleanup || { flag: flagUnderCursor() };
  if (!c.flag) return vscode.window.showInformationMessage("Clean up a flag first (fs: Clean up this flag).");
  const title = `Remove feature flag ${c.flag}` + (c.winner ? ` (keep ${c.winner})` : "");
  const body = `Removes the \`${c.flag}\` flag from the code, keeping ${c.winner ? `the ${c.winner} variation` : "the live behaviour"}. `
    + `The flag is archived in Flagsmith only after this ships and apps stop reading it (fs watch).`;
  const cmd = `git checkout -b remove-${c.flag} 2>/dev/null; git add -A && git commit -m "${title}" && git push -u origin HEAD && `
    + `gh pr create --title "${title}" --body "${body.replace(/"/g, '\\"')}"`;
  const t = vscode.window.createTerminal({ name: "fs: PR", cwd: vscode.workspace.workspaceFolders && vscode.workspace.workspaceFolders[0].uri.fsPath });
  t.show();
  t.sendText(cmd, false);     // typed, not run: you read it and press Enter (pushing code is your call)
  vscode.window.showInformationMessage("The PR command is typed in the 'fs: PR' terminal. Check it, then press Enter.");
  out.appendLine(`\n› Open PR for ${c.flag}\n    Same in a terminal: ${cmd}`);
  const next = await vscode.window.showInformationMessage(
    `Archive ${c.flag} in Flagsmith once apps stop reading it? fs will watch for that and ask you to approve.`, "Yes, watch it", "Not now");
  if (next === "Yes, watch it") await run("watch", `tell me when ${c.flag} has no reads for 3 days, until I say stop`);
}

// ---------------- sidebar ----------------

class Tree {
  constructor(load) {
    this.load = load;
    this.ev = new vscode.EventEmitter();
    this.onDidChangeTreeData = this.ev.event;
  }
  fire() { this.ev.fire(); }
  getTreeItem(x) { return x; }
  async getChildren() {
    try { return await this.load(); } catch (e) { return [new vscode.TreeItem(`${e.message}`)]; }
  }
}

async function loadWatches() {
  if (!auth && !(await connect())) return [new vscode.TreeItem("Not connected: in a terminal, fs login")];
  const d = await api("/api/watches");
  if (!d.watches.length) {
    const t = new vscode.TreeItem("Nothing watched. Right-click a flag name → fs: Watch this flag");
    t.command = { command: "fs.watch", title: "Watch" };
    return [t];
  }
  return d.watches.map((w) => {
    const t = new vscode.TreeItem(`#${w.id}  ${w.describe}`);
    t.description = w.until ? `ends ${w.until}` : "until you stop it";
    t.tooltip = `${w.text || w.describe}\nIn a terminal: fs stop ${w.id}`;
    t.contextValue = "watch";
    t.watchId = w.id;
    t.iconPath = new vscode.ThemeIcon("eye");
    return t;
  });
}

async function loadAlerts() {
  if (!recent.length) return [new vscode.TreeItem("No alerts yet")];
  return recent.slice(0, 30).map((a) => {
    const t = new vscode.TreeItem(a.title);
    t.description = new Date(a.created * 1000).toLocaleString();
    t.tooltip = [diffOf(a), `watch ${(a.body.watches || []).map((w) => "#" + w).join(", ")}`, "In a terminal: fs alerts --history"]
      .filter(Boolean).join("\n");
    t.iconPath = new vscode.ThemeIcon(a.severity === "critical" ? "error" : a.severity === "warn" ? "warning" : "bell");
    t.command = { command: "vscode.open", title: "Open", arguments: [vscode.Uri.parse(link(a))] };
    return t;
  });
}

// ---------------- activation ----------------

function activate(context) {
  out = vscode.window.createOutputChannel("fs");
  status = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
  status.command = "fs.showAlerts";
  setStatus("$(bell) fs", "Connecting to your fs agent…");
  watchesTree = new Tree(loadWatches);
  alertsTree = new Tree(loadAlerts);
  const reg = (id, fn) => context.subscriptions.push(vscode.commands.registerCommand(id, async (...a) => {
    try { await fn(...a); } catch (e) { vscode.window.showErrorMessage(`fs: ${e.message}`); }
  }));

  context.subscriptions.push(status, out,
    vscode.window.registerTreeDataProvider("fsWatches", watchesTree),
    vscode.window.registerTreeDataProvider("fsAlerts", alertsTree));

  reg("fs.showAlerts", async () => {
    unread = 0;
    refreshBadge();
    const items = recent.slice(0, 20).map((a) => ({ label: a.title, description: new Date(a.created * 1000).toLocaleTimeString(),
      detail: diffOf(a), a }));
    items.push({ label: "$(link-external) Open full alert history", detail: "In a terminal: fs alerts --history", a: null });
    const pick = await vscode.window.showQuickPick(items, { placeHolder: "Recent fs alerts" });
    if (pick) open(link(pick.a));
  });
  reg("fs.openHistory", () => open(link(null)));
  reg("fs.cleanupFlag", (arg) => cleanupFlag(arg));
  reg("fs.openPR", () => openPR());
  reg("fs.approvals", async () => {
    const d = await api("/api/approvals");
    if (!d.approvals.length) return vscode.window.showInformationMessage("Nothing waiting for your approval. (Terminal: fs approvals)");
    const pick = await vscode.window.showQuickPick(d.approvals.map((r) => ({ label: `#${r.id} ${r.summary}`, description: r.from, r })),
      { placeHolder: "Requests waiting for you" });
    if (pick) await approvalToast(pick.r);
  });
  reg("fs.watchFlag", async () => {
    const flag = flagUnderCursor() || (await vscode.window.showInputBox({ prompt: "Which flag?" }));
    if (!flag) return;
    const how = await vscode.window.showQuickPick(["today", "for the next 2 days", "for a week", "until I say stop"],
      { placeHolder: `Watch ${flag} for how long?` });
    if (how) await run("watch", `tell me if anyone changes ${flag} ${how}`);
  });
  reg("fs.watch", async () => {
    const t = await vscode.window.showInputBox({ prompt: "What should fs watch?", placeHolder: "tell me if anyone edits a segment this week" });
    if (t) await run("watch", t);
  });
  reg("fs.ask", async () => {
    const t = await vscode.window.showInputBox({ prompt: "Ask fs (read-only)", placeHolder: "is dark mode on in prod?" });
    if (t) await run("ask", t);
  });
  reg("fs.do", async () => {
    const t = await vscode.window.showInputBox({ prompt: "Ask fs to do something (you approve every change)", placeHolder: "turn on dark mode in development" });
    if (t) await run("do", t);
  });
  reg("fs.stopWatch", async (item) => {
    const id = item && item.watchId;
    if (!id) return;
    await api(`/api/watches/${id}/stop`, { method: "POST" });
    vscode.window.showInformationMessage(`Stopped watch #${id}. In a terminal: fs stop ${id}`);
    watchesTree.fire();
  });
  reg("fs.refresh", async () => { auth = null; await poll(); watchesTree.fire(); alertsTree.fire(); });
  reg("fs.cardAction", (id, action, approver) => cardAction(id, action, approver));
  registerChat(context);

  poll(true).then(() => { watchesTree.fire(); alertsTree.fire(); });
  const every = Math.max(2, vscode.workspace.getConfiguration("fs").get("pollSeconds") || 5) * 1000;
  timer = setInterval(() => poll(false), every);
  context.subscriptions.push({ dispose: () => clearInterval(timer) });
}

function deactivate() {
  if (timer) clearInterval(timer);
}

module.exports = { activate, deactivate };
