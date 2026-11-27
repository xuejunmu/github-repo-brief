# github-repo-brief

> 给任何一个 GitHub 仓库，出一份**能逐条核对**的解读：它是什么、解决什么问题、怎么跑起来、能用在哪、还值不值得依赖。

## 它解决的问题

你打开一个仓库，README 告诉你"这是一个高性能、优雅、生产就绪的 XX 框架"。
然后你发现：装不上、没有示例、两年没提交、许可证缺失。

市面上不缺"总结 README"的工具，缺的是**把事实和判断分开**的工具：

- `digest.md` —— 脚本抓的**事实**：语言占比、文件结构、测试/CI/文档有没有、README 里到底给了哪些命令、最近发布和提交、贡献者分布、许可证。每一条都来自 GitHub API，可核对。
- `brief.md` —— 模型写的**判断**，每条都必须指回上面的事实；给不出证据就写"仓库未说明"。

判断可以被反驳，事实不行。这是它和"AI 帮你总结一下"的根本区别。

## 它长什么样

对 `chalk/chalk` 跑一次，事实部分大致是这样（完整样例见 `examples/chalk/digest.md`）：

| 字段 | 值 |
|---|---|
| 主语言 | JavaScript（100%） |
| 文件 | 35 个（已忽略依赖目录） |
| 测试 / CI / 文档目录 | 有 / 有 / 无 |
| README 可执行命令 | 1 条 |
| 最近发布 | 有，且在一年内 |
| 贡献者 | 67 位 |
| 结构粗评分 | 86/100（A） |

注意最后一行只是**结构分**：它只说明"该有的都有"，不说明代码好不好。README 里写得很清楚。

## 用法

### 先登录（强烈推荐）

未登录时 GitHub 只给 **60 次/小时**，一个仓库约要 8–10 次请求，批量或大仓库很容易撞墙。登录后是 **5000 次/小时**，私有库也能读。

```powershell
python scripts/repo_digest.py login     # 自动弹浏览器，你复制，脚本自己读剪贴板
python scripts/repo_digest.py status    # 看是否已登录、剩余配额
python scripts/repo_digest.py logout    # 删掉本地保存的 token
```

`login` 会直接打开 GitHub 的 token 创建页（经典 token，已预填 `public_repo` 权限）：点 **Generate token** → 点 **复制** → 回到终端按回车，脚本从剪贴板取值、校验、保存。全程不用手打。
不想弹浏览器就加 `--no-browser`；只想直接读剪贴板就 `login --from-clipboard`。

token 怎么拿：GitHub → 头像 → Settings → Developer settings → Personal access tokens → Fine-grained tokens → 新建，Repository access 选 *Public repositories (read-only)* 就够；要读私有库才给对应仓库权限。

token 存在 `%APPDATA%\github-repo-brief\token`（macOS/Linux 为 `~/.config/github-repo-brief/token`），不会进仓库。脚本也认 `GITHUB_TOKEN` / `GH_TOKEN` 环境变量；装了 `gh` 还能直接用 `gh auth token`。

### 当命令行工具

```bash
python scripts/repo_digest.py https://github.com/chalk/chalk
python scripts/repo_digest.py owner/repo --out mydir
```

只需 Python 3.10+，无第三方依赖。输出 `digest.md` + `data.json`。

### 当 Agent Skill

把整个目录放进你的 skills 目录（例如 `.user_skills/github-repo-brief/`），然后直接说：

> 帮我看看 github.com/xxx/yyy 这个仓库是干嘛的，能不能用，适合用在哪。

Agent 会按 `SKILL.md` 的流程跑脚本、读事实、写 brief，并按模板输出七节内容：
定位 / 解决什么问题 / 怎么跑起来 / **能用在哪** / 技术构成 / 成熟度与风险 / 给三类人的结论。

## 不做的事

- 只读公开信息，**不改仓库、不提 PR、不写代码**。
- 不做代码质量审计和安全审计。发现依赖可疑，只标"未审计"。
- 不用 star 数当质量。星标多只代表传播广。
- 不对**人**做评价。

## 已知限制

| 限制 | 说明 |
|---|---|
| 未登录限流 | 60 次/小时，一个仓库约 8–10 次请求。`login` 后是 5000 次/小时 |
| 超大仓库文件树被截断 | GitHub 只返回前 10 万条；报告里会明确标注"清单不完整" |
| 评分是结构分 | 只看测试/CI/发布/活跃度，不代表代码质量 |
| 单一数据源 | 只用 GitHub API；不抓包管理器下载量、不查 CVE |

## 路线图

- [ ] 一次比较 3–5 个同类仓库（选型场景）
- [ ] `brief` 模板出英文版 / 团队内部评审版
- [ ] GitLab / Gitee 适配（API 形状接近，适配层很小）
- [ ] 把 brief 直接渲染成静态页（一仓库一页）

## 许可证

MIT。模板（`SKILL.md` 里的七节结构）才是这个项目真正有价值的部分，欢迎改。
