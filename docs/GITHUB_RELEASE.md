# GitHub 首次开源发布：逐步操作

适用包：`animon-open-source-clean-20261114-v01.zip`。本指南整理于 2026-11-14，尚未替你创建仓库或发布。推荐先用 Git 暂存区检查，再推送；无需在发布目录填入真实 API key。

## 1. 准备账号与工具

1. 注册 / 登录 [GitHub](https://github.com/)，验证邮箱；建议开启两步验证。
2. Windows 安装 [Git for Windows](https://git-scm.com/downloads/win)。发布检查需要 Python 3.10 或以上，可从 [Python 官网](https://www.python.org/downloads/)安装。
3. 新开 PowerShell，运行 `git --version` 与 `py -3 --version` 确认工具可用。
4. GitHub 头像 → **Settings → Emails**，开启 **Keep my email addresses private**；可再开启 **Block command line pushes that expose my email**。复制该页给出的专属 noreply 地址，下一步配置时使用，不要凭格式猜测地址。

## 2. 解压并进入正确目录

解压新包，进入包含 `README.md`、`LICENSE`、`animon.py`、`.gitignore`、`.env.example` 的 `animon` 文件夹。不要把 ZIP 文件本身作为唯一源码上传，也不要在仓库根目录多套一层 `animon/`。

下面路径仅为示例，改成你的实际位置：

```powershell
Set-Location "D:\OpenSource\animon"
py -3 tools/check_release.py
```

新包应显示无发现。发布副本建议与日常运行副本分开，避免把新生成的对话、日志、录音和真实配置再次打包。

## 3. 初始化本地 Git，并保护提交者邮箱

包内没有旧 `.git`，可以从新的提交历史开始：

```powershell
git init -b main
git config user.name "YOUR_PUBLIC_NAME"
git config user.email "YOUR_GITHUB_NOREPLY_EMAIL"
```

将 `YOUR_PUBLIC_NAME` 改为你愿意公开的署名；将 `YOUR_GITHUB_NOREPLY_EMAIL` 替换为第 1 步复制的完整地址。这些命令只设置当前仓库。

## 4. 暂存并检查真正要上传的内容

```powershell
git add .
git status --short
git diff --cached --name-only
py -3 tools/check_release.py --staged
git diff --cached
```

确认公开空模板 `.env.example` 在列表中；`.env`、数据库、JSONL、日志、音频、模型权重不在列表中。检查器读取 Git 暂存的文件版本，不能只把工作区改干净而忘记重新暂存。

如不小心暂存了文件，可用 `git rm --cached -- "文件相对路径"` 取消跟踪，文件会留在本机；确认内容和忽略规则正确后再检查。检查失败时先修正原因，不绕过扫描。

本包沿用已有 Apache 2.0。确认你有权发布其中的自有代码与角色内容；第三方服务、模型和声音权利不由该许可证授予。

## 5. 创建第一次提交

```powershell
git commit -m "Prepare initial open-source release"
```

此时只生成本地提交，还没有传到 GitHub。

## 6. 在 GitHub 创建空仓库

1. 打开 [新建仓库](https://github.com/new)。
2. **Owner**：选择自己的账号。
3. **Repository name**：建议 `animon`；同名被自己占用时换一个名称。
4. **Description**：可填写 `A character-based AI companion prototype with local memory and optional voice interaction.`
5. **Visibility**：选择 **Public**。这会公开源代码、提交历史和之后的公开讨论。
6. 不启用自动生成 README，不另选 `.gitignore` 或 License，本包已包含它们。
7. 点击 **Create repository**，保留页面给出的 HTTPS 地址。

若暂时只想自己预览，可先选 Private，核对后到 Settings → General → Danger Zone → Change repository visibility 改为 Public；这只是可选路径。

## 7. 连接并推送

把下例的 `YOUR_GITHUB_USERNAME` 和仓库名替换为第 6 步得到的真实地址：

```powershell
git remote add origin https://github.com/YOUR_GITHUB_USERNAME/animon.git
git push -u origin main
```

Git for Windows 的凭据管理器可能弹出浏览器登录。完成 GitHub 授权即可；不要把模型 API key 当成 GitHub 登录凭据，也不要把访问令牌嵌进 remote URL。若已有 `origin`，先 `git remote -v` 核对，再按实际仓库更新地址。

## 8. 检查公开结果

刷新仓库主页，确认：

- 根目录直接显示 README、LICENSE 和 `animon.py`，README 自动渲染。
- 文档相对链接可打开，许可证显示为 Apache-2.0。
- 没有真实环境文件、运行数据或旧 Git 历史。
- **About** 可填简介及 `ai-companion`、`llm`、`python`、`memory`、`cli` 等 Topics。
- 保留 Issues 方便反馈；尚未填写真实链接的外部徽章或作者联系信息不必添加。

## 9. 开启安全功能

在仓库 **Settings → Security and quality → Advanced Security** 中查看可用功能。GitHub 可能调整界面名称，以功能名称为准：

- 启用 / 确认 **Secret Protection / Secret scanning**。
- 单独确认 **Push protection** 已启用，不能假定它随仓库公开而自动打开。
- 开启 **Private vulnerability reporting**，使 `SECURITY.md` 中的私密报告入口可用。
- 开启 **Dependency graph / Dependabot alerts**，便于后续发现依赖风险。

这些功能检测范围有限，不代表所有隐私都能被自动识别。

## 10. 发布第一个版本

1. 仓库主页右侧 **Releases → Draft a new release**。
2. **Choose a tag** 输入 `v0.1.0`，选择创建新标签，Target 选 `main`。这是首次预览的建议版本号。
3. 标题可填 `Animon v0.1.0 — Open-source preview`。
4. 说明写明：文字对话、角色、长期记忆、关系状态、可选语音；当前为原型；真实 API / 语音环境需用户配置。
5. 可上传本次干净 ZIP 作为附件；GitHub 也会自动提供对应标签的源码归档。
6. 当前适合作为预览发布，勾选 **This is a pre-release**。
7. 点击 **Publish release**。

## 11. 从公开仓库做一次下载检查

用另一个新目录克隆或下载仓库，按 README 安装文字模式，运行测试。需要真实对话时只在该本机副本填写 `.env`；不要把运行后的整个目录再上传。

分享仓库地址和 Release 地址即可。后续修改流程：修改文件 → 测试 → `git add .` → 暂存区检查 → `git diff --cached` → commit → push；功能版本更新时补充 CHANGELOG，再发布新标签。

## 可选：只用网页上传

本包体积很小，也可以在第 6 步创建仓库后，选择 **uploading an existing file** 或 **Add file → Upload files**，把解压后 `animon` 里面的文件和子目录上传到根目录，再点击提交。

这条路径不会执行 `.gitignore`；只能选未填真实配置、未生成运行数据的干净副本。确保 `.gitignore`、`.env.example` 也上传，不能只上传 ZIP。网页每批最多 100 个文件、单文件最多 25 MiB，本包在该范围内。完成后继续第 8—11 步。

## 遇到问题

- **仓库只有 ZIP，没有源码页面**：把解压后的内容上传到根目录。
- **推送说缺少身份**：补充第 3 步 `user.name` 与专属 noreply 地址。
- **non-fast-forward**：通常是远端已经有独立提交。新建仓库时保持空仓库；已有内容需先克隆再整合，不直接强制覆盖。
- **扫描发现真实 key**：先撤销 / 轮换，再清理文件和相关历史；仅删当前一行不够。
- **发布后 README 链接失效**：核对是否多嵌套目录，或漏传 `docs/`。

## 官方参考

- [将本地代码加入 GitHub](https://docs.github.com/en/migrations/importing-source-code/using-the-command-line-to-import-source-code/adding-locally-hosted-code-to-github?platform=windows)
- [创建新仓库](https://docs.github.com/en/repositories/creating-and-managing-repositories/creating-a-new-repository)
- [添加文件与网页上传限制](https://docs.github.com/en/repositories/working-with-files/managing-files/adding-a-file-to-a-repository)
- [提交邮箱](https://docs.github.com/en/account-and-profile/how-tos/email-preferences/setting-your-commit-email-address)
- [安全功能设置](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/enabling-features-for-your-repository/managing-security-and-analysis-settings-for-your-repository)
- [私密漏洞报告](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/configure-vulnerability-reporting/configure-for-a-repository)
- [管理 Release](https://docs.github.com/en/repositories/releasing-projects-on-github/managing-releases-in-a-repository)
