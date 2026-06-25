# DuoManager Policy

## No Local Chat Answers

DuoManager must not answer user chat requests by parsing message text and
returning hard-coded, prewritten, template, keyword-based, or heuristic
"local" assistant responses.

Forbidden:

- greeting detectors such as "привет", "салам", or "hello" with prepared
  replies;
- model or identity detectors such as "что ты за модель" with prepared replies;
- local filesystem question detectors that bypass the model and compose a chat
  answer;
- any regex, keyword, or phrase router that pretends to be the assistant.
- fixed "wait N seconds after an answer" timers used as a fake final-answer
  detector.

Allowed:

- protocol compatibility responses required by clients, for example model list,
  health/status JSON, title/no-op system calls;
- executing explicit workflow/tool actions requested by the model, for example
  list_dir, read_file, grep, or shell_command;
- returning factual JSON from DuoManager API endpoints such as `/api/status`;
- internal error messages and logs.

Rule:

For `/v1/chat/completions` and `/v1/messages`, user-visible assistant content
must come from GitLab Duo / the selected model, except narrow API compatibility
responses that are not user chat. DuoManager may provide context and execute
tools, but must not impersonate the model with prepared answers.

If a simple local task is too slow, fix the direct protocol, session reuse, or
tool/action lifecycle. Final-answer detection must be based on protocol
events/checkpoints, not on assistant wording or blanket timers. Do not add
canned chat answers.
