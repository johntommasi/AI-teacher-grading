# 卷子拍照归档（paper-scan）

手机拍照，按学生姓名自动归档到电脑文件夹的小工具。用于学生卷子自动批阅流程的前置环节：老师用手机连拍卷子，照片自动落到电脑 `photos/<姓名>/01.jpg、02.jpg…`，后续交给 AI 阅卷。

## 特点

- 单文件、零依赖：`server.py` 内嵌页面，Python 3 标准库即可运行
- 手机浏览器直接用，无需装 App
- 局域网（Tailscale）直连：电脑开服务，手机开 Tailscale 访问
- HTTPS 网页内连拍：点一下拍一张，不弹确认；无证书时自动回退系统相机
- 自动压缩（长边 1800 JPEG）、并发上传、超时重试、失败可点击重传
- 按姓名建文件夹、按拍摄顺序编号，重传幂等覆盖不乱序

## 用法

电脑运行（需已装 Tailscale 并登录）：

```bash
python server.py          # 默认 8000 端口
python server.py 8001     # 指定端口
```

或双击打包好的 `卷子拍照.exe`（Windows，用 PyInstaller 打包：`pyinstaller --onefile --console server.py`）。

终端会打印手机访问地址：

- 连拍（推荐）：`https://<机器名>.<tailnet>.ts.net:8443`
- 备用：`http://100.x.x.x:8000`

手机与电脑都开着 Tailscale，手机浏览器打开地址：

1. 输入学生姓名 → 开始拍摄
2. 页面内相机画面，点“拍一张”或点画面直接拍，可连续拍
3. “下一位”换人

照片保存在程序同目录的 `photos/<姓名>/01.jpg、02.jpg…`

## HTTPS 证书

连拍需要 HTTPS。程序启动时会调用 `tailscale cert` 自动申请 Let's Encrypt 证书（存在 `certs/`，60 天内复用）。需在 Tailscale 管理台 DNS 页面启用 HTTPS Certificates。

没有证书时自动回退到系统相机拍照（每张需确认）。

## 目录

```
server.py    # 单文件服务（内嵌页面）
photos/      # 照片，按姓名分文件夹（不入库）
certs/       # TLS 证书（不入库）
```
