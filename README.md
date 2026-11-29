# QOJ Submitter

一个直接与 QOJ 通信的命令行工具，支持登录、绑定比赛、下载样例和提交代码。无需常驻服务、浏览器扩展或油猴脚本。

支持 `qoj.ac` 和 `contest.ucup.ac`；每个站点的登录会话和比赛绑定分别保存。

## 安装

需要 Python 3.10 或更新版本、Git 和 [pipx](https://pipx.pypa.io/)。初次安装、更新和重装都使用同一条命令。

```bash
pipx install --force 'git+https://github.com/LittleDrinks/qoj-submitter.git'
```

这条命令会安装 GitHub 默认分支的最新提交。如果网络出错，恢复连接后直接重跑。

安装后提供 `qoj`、`qoj-submit` 和 `submit`。已有同名命令时，`--force` 会覆盖 pipx 命令目录里的同名入口。

## 快速开始

```bash
qoj login                 # 在本机输入用户名和密码
qoj contest 3387          # 绑定比赛，也可传比赛 URL
qoj status                # 查看当前站点、登录状态和绑定比赛
qoj samples               # 下载当前比赛样例到 ./samples.zip
qoj submit --dry-run A.cpp
qoj submit A.cpp
```

登录 Universal Cup 站点时显式指定地址：

```bash
qoj login --url https://contest.ucup.ac
```

`qoj login` 默认登录 `https://qoj.ac`，成功后切换当前站点。比赛绑定按站点独立保存；绑定比赛不会报名或启动虚拟比赛。

`qoj login` 会先读取登录表单，再询问用户名和密码。遇到 Cloudflare 时，终端会给出登录页链接，并在交互式终端里尝试用默认浏览器打开。如果 `qoj status` 已显示你要用的账号，可以继续使用已保存的 CLI 会话。

## 提交

`qoj submit` 和 `qoj-submit` 使用相同参数。默认从文件名推断题号和语言，例如 `A.cpp` 对应 A 题、C++20。

```bash
qoj-submit A.cpp
qoj-submit -p B -l C++23 solution.cpp
qoj-submit -c 3387 -p A -y A.cpp
```

`-c` 临时指定比赛，`-p` 指定题号，`-l` 指定题目支持的语言，`-y` 跳过确认。当前支持单文件提交；`--dry-run` 检查提交信息但不发送提交。

提交后会输出已确认的提交链接。如果站点跳转到提交列表，工具会查询新增记录并核对账号、题目、语言和源码，最多查询三次；不会自动重发代码。如仍无法确认结果，请先在站点的提交列表检查，避免重复提交。

当 Cloudflare 拦截 `qoj submit` 或 `qoj recover` 时，终端会打印网页地址。在交互式终端里，命令也会尝试用系统默认浏览器打开该页，WSL 会调用 Windows 的默认浏览器。用你平时登录 QOJ 的浏览器打开链接，按网页提示验证或登录。浏览器通过验证后，终端仍可能遇到 Cloudflare 拦截。

- **上传前被拦截**时，可在浏览器打开题目页并手动上传原文件。如果终端列出了已有的待确认操作，先查回执。
- **上传后查不到回执**时，先在浏览器打开比赛的提交列表，核对账号、题目和提交时间。未确认之前先别重交。可用终端给出的 `qoj recover 操作号` 再查回执，该命令只读。

```bash
qoj submit --no-browser A.cpp           # 只打印链接和下一步
qoj submit --browser /path/to/firefox A.cpp
```

## 样例

```bash
qoj samples                     # 当前绑定比赛，写入当前目录
qoj samples -c 3575             # 临时指定比赛，不改变绑定
qoj samples -o ~/contest        # 指定已存在的输出目录
qoj samples --force             # 允许覆盖已有输出文件
```

`samples.zip` 中按 `samples-A/1.in`、`samples-A/1.ans` 的格式保存样例。遇到无答案的输入、交互题或其他特殊附件时，命令会输出警告，并将原始内容保存在 `attachment-extras.zip`；不会生成不存在的答案。无附件的题目会在命令输出中标明。已有压缩包默认不会被覆盖。

## 会话与安全

密码只用于交互式登录，不保存到配置文件。站点会话和配置保存在 `~/.local/share/qoj-submitter/`，若设置 `XDG_DATA_HOME` 则保存在其 `qoj-submitter/` 子目录。会话文件包含登录凭据，请勿分享。会话过期后重新登录。

安全验证或双因素认证可能需要在站点上处理；当前 CLI 不支持双因素认证。使用本工具时请遵守比赛和站点规则。

## 诊断

命令在 `~/.local/share/qoj-submitter/operations.sqlite3` 记录最近 2000 条诊断事件，包括读取状态与响应大小、表单解析结果、提交和恢复过程。

```bash
qoj diagnostics                 # 最近 200 条
qoj diagnostics 19 --lines 50   # 单个操作
qoj diagnostics --export /tmp/qoj-diag.sqlite3
```

导出文件包含诊断事件和不含源码的操作状态；遇到错误时附上它即可定位。

## 开发与帮助

```bash
python -m pip install -e .
python -m unittest discover -s tests -v
qoj --help
```

问题和建议请提交至 [GitHub Issues](https://github.com/LittleDrinks/qoj-submitter/issues)。许可见 [LICENSE](LICENSE)。
