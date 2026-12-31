# 卷子拍照归档（paper-scan）

手机拍照，按学生姓名自动归档到电脑文件夹的小工具。用于学生卷子自动批阅流程的前置环节：老师用手机连拍卷子，照片自动落到电脑 `photos/<姓名>/01.jpg、02.jpg…`，后续交给 AI 客户端（WorkBuddy、豆包、DeepSeek 等）阅卷。

## 特点

- 单文件、免安装、免授权：`server.py` 内嵌页面，双击 exe 即用
- 手机浏览器直接用，无需装 App、无需同一 WiFi
- 优先用 Tailscale 内网 HTTPS 直连（速度快，需电脑和手机登录同一 Tailscale 账号）；未安装/未登录 Tailscale 时自动回退到内置 cloudflared 公网通道（`tunnel.json` 命名隧道优先）
- 全屏取景连拍：相机自动按手机屏幕方向取竖屏画面并全屏铺满（接近原相机视场，不再只显示中间一条/放大），点快门或点画面任意处直接拍，不弹确认，可连续拍
- 高画质：优先用 `ImageCapture.takePhoto()` 拍原图，压缩为长边 2400、质量 0.88 的 JPEG
- 支持一键切到系统相机（右下角「系统相机」），用完自动恢复网页相机
- 并发上传、25 秒超时自动重试 2 次、失败缩略图标红可点重传
- 按姓名建文件夹、按拍摄顺序编号，重传幂等覆盖不乱序
- 可选固定域名：程序目录放 `tunnel.json`（`{"token":"...","hostname":"..."}`）即自动走 Cloudflare 命名隧道，否则用免费快速隧道

## 老师怎么用

1. 双击 `卷子拍照.exe`
2. 程序自动优先建立 Tailscale HTTPS 通道（没有则自动走公网通道），并弹出二维码页面
4. 手机扫码打开拍照页 → 输入学生姓名 → 开始拍摄 → 点“拍一张”或点画面任意处，连拍连传
5. 照片存到 `photos/<姓名>/01.jpg`，序号即页码顺序

> 每次重启程序公网地址会变，重新扫码即可；使用 Tailscale 时地址固定不变。

## 开发者用法

```bash
python server.py            # 默认 8000 端口
python server.py 8001       # 指定端口
```

环境变量 `PAPERSCAN_NO_QR=1` 可关闭自动弹出二维码页（调试用）。

打包（需要把 `cloudflared.exe` 放在同目录）：

```bash
python -m PyInstaller --onefile --console --clean --name 卷子拍照 \
  --add-binary "cloudflared.exe;." --collect-submodules qrcode server.py
```

依赖：`qrcode`（二维码）、`pyinstaller`（打包）。

## 目录

```
server.py        # 单文件服务（内嵌页面 + 隧道）
cloudflared.exe  # 隧道程序（打包时内置进 exe，不入库）
photos/          # 照片，按姓名分文件夹（不入库）
```
