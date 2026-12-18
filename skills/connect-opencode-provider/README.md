# connect-opencode-provider

Connect an OpenAI-compatible API relay that is not in OpenCode's built-in
`/connect` catalog. The bundled Python script probes the API base URL, fetches
`/models`, and prints an OpenCode V2 provider entry as JSON; the agent then
merges it into `opencode.json` or `opencode.jsonc` and saves the API key beside
the config.

## Requirements

- An agent with local shell and filesystem access.
- Python 3.11+ available as `python3`, `py -3`, or `uv run python`.
- The relay API base URL and API key.
- OpenCode config path, usually `~/.config/opencode/opencode.json` or
  `opencode.jsonc`.

## Copy-paste prompt

Send this message to the user's agent after replacing `<base-url>` and
`<api-key>`:

```text
使用 connect-opencode-provider skill 帮我配置 OpenCode 的中转站 provider.

先读取 skill 说明:
https://skills.ak1ra.xyz/connect-opencode-provider/SKILL/
若无法解析网页 HTML, 改读 GitHub 原始 Markdown:
https://raw.githubusercontent.com/ak1ra-komj/agents-skills/master/skills/connect-opencode-provider/SKILL.md

需要运行脚本时, 下载以下任意一个地址:
https://skills.ak1ra.xyz/connect-opencode-provider/scripts/connect_provider.py
https://raw.githubusercontent.com/ak1ra-komj/agents-skills/master/skills/connect-opencode-provider/scripts/connect_provider.py

如果这个中转站之前已经配置过, 就更新现有的 provider 配置和模型列表, 并保留其他 provider 和设置.

按 skill 的流程处理: 先运行脚本获取模型列表并把要修改的 provider、模型数量和配置文件路径给我确认, 再备份并合并到 OpenCode 配置, 同时保存 key 文件. 不要回显我的 API key.

中转站 base URL: <base-url>
API key: <api-key>
```

The prompt is in Chinese for direct forwarding; adjust the wording for other
languages.

## Remote distribution

After pushing to `master` and deploying the docs workflow, these URLs resolve:

- Skill page: `https://skills.ak1ra.xyz/connect-opencode-provider/SKILL/`
- Script: `https://skills.ak1ra.xyz/connect-opencode-provider/scripts/connect_provider.py`
- Reference page: `https://skills.ak1ra.xyz/connect-opencode-provider/references/relay-formats/`
- Raw Markdown:
  `https://raw.githubusercontent.com/ak1ra-komj/agents-skills/master/skills/connect-opencode-provider/SKILL.md`
- Raw script:
  `https://raw.githubusercontent.com/ak1ra-komj/agents-skills/master/skills/connect-opencode-provider/scripts/connect_provider.py`

The docs site serves the skill page as HTML and copies the Python script as a
static file. Agents that cannot parse HTML reliably should use the raw GitHub
URLs. If both sites are unreachable, send the whole
`skills/connect-opencode-provider/` directory instead.

## Security

The API key is pasted into the agent conversation and may appear in tool logs.
Use a relay sub-key with a spending limit when available, and do not commit the
generated `<provider-id>.key` file or the OpenCode config containing its path.
