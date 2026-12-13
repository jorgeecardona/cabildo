# Role tools

Use a role tool when one role should offer a service to the others: a reviewer that checks a
diff, a writer that rephrases a text. The caller sends arguments and gets text back.

Today a tool is answered by one model call. A tool that runs a program (`command`) and a tool
that asks a person first (`confirm`) are read and listed, and a call to them is refused.

## Define a tool

Write each tool in your machine config, `~/.cabildo/config.toml`. A repo's own config cannot
define a tool, because a cloned repo could make your machine run a model on your account.

```toml
[roles.reviewer.tools.review]
text = "Review a diff and list the bugs."
model = "claude-haiku-4-5"
prompt = "Review this diff. List real bugs only.\n{diff}"
callers = ["engineer"]           # only these roles see and call it
per_day = 20                     # calls in 24 hours
usd_per_day = 0.50               # dollars in 24 hours

[roles.reviewer.tools.review.params.diff]
type = "string"
max_chars = 20000
```

A `{name}` in the prompt is an argument. If you declare no `params`, each `{name}` is a required
string. Put the table in `[project.<name>.roles.<role>.tools.<tool>]` to set it for one project.

| Key | Default | Meaning |
|---|---|---|
| `model` and `prompt` | required | The model that answers, and the prompt with `{name}` slots. |
| `text` | none | What the tool does. The caller reads it in `role_tools`. |
| `callers` | any role | The roles that may call it. |
| `per_day` | 50 | The most calls in 24 hours (1 to 1000). |
| `usd_per_day` | 1.0 | The most dollars in 24 hours (0.01 to 100). |
| `timeout` | 120 | Seconds before the call fails (5 to 600). |
| `params.<name>` | inferred | `type` (`string`, `integer`, `number`, `boolean`), `text`, `required`, `max_chars`. |

## Call a tool

1. `role_tools` lists the tools your role may call, with their arguments.
2. `role_tool(role="reviewer", tool="review", args={"diff": "..."})` waits up to 50 seconds and
   returns the `result`.
3. If it returns `status` `queued` or `running`, call `role_tool_wait(id=...)` until it ends.

A session with no role sees no tools. A role does not see its own tools.

## What cabildo does

- The daemon runs the call, at most 2 at once. The caller session does not hold it.
- The model gets no tools and no files. It cannot read or write anything.
- Arguments go inside a fence with a random id, marked as data. An argument cannot close the
  fence, and the prompt tells the model to ignore instructions inside it.
- The row in `tool_requests` keeps the argument size and a hash, not the text. The text is
  dropped when the call ends.
- The first check at `submit` and a second one when the call runs refuse a call over `per_day`
  or `usd_per_day`.
- `cabildo cost` lists calls, tokens and dollars of each tool for 24 hours and 7 days.

`callers` is a filter and not a security boundary: a session names its own role with `set_role`.
The controls that hold are the machine-only config, the daily caps and the model having no tools.

## Cost of one call

Measured on 2026-12-13 with `claude -p` and Haiku:

| Call | Input tokens | Time |
|---|---|---|
| Plain `claude -p`, empty prompt | about 81,000 | 6.1 s |
| Cabildo's call (short system prompt, no tools, no slash commands, no settings) | about 400 | 0.8 s |

Cabildo uses the small call, so a tool costs about what its prompt costs. The call runs under
your Claude login, so it needs no API key.
