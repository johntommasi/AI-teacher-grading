# 卷子拍照归档（paper-scan）

手机拍照，按学生姓名自动归档到电脑文件夹的小工具。用于学生卷子自动批阅流程的前置环节：老师用手机连拍卷子，照片自动落到电脑 `photos/<姓名>/01.jpg、02.jpg…`，后续交给 AI 客户端（WorkBuddy、豆包、DeepSeek 等）阅卷。

## 特点

- 单文件、免安装：`server.py` 内嵌页面，双击 exe 即用
- 手机浏览器直接用，无需装 App、无需同一 WiFi
- 自动建立公网 HTTPS 通道（内置 cloudflared 免费快速隧道，免注册）
- 全屏取景连拍：相机画面铺满手机屏幕，点快门或点画面任意处直接拍，不弹确认
- 高画质：请求 3840×2160，优先用 `ImageCapture.takePhoto()` 拍原图，压缩为长边 2400、质量 0.88 的 JPEG
- 支持一键切到系统相机（右下角「系统相机」），用完自动恢复网页相机
- 并发上传、25 秒超时自动重试 2 次、失败缩略图标红可点重传
- 按姓名建文件夹、按拍摄顺序编号，重传幂等覆盖不乱序
- 离线授权码：Ed25519 签名，一码绑定一台电脑，7 天免费试用
- 可选固定域名：程序目录放 `tunnel.json`（`{"token":"...","hostname":"..."}`）即自动走 Cloudflare 命名隧道，否则用免费快速隧道

## 老师怎么用

1. 双击 `卷子拍照.exe`
2. 首次启动会显示**本机机器码**（如 `02B8-4238-732F`），把它发给卖家换授权码；直接回车可先试用 7 天
3. 粘贴授权码后回车，程序自动建立公网通道，并弹出二维码页面
4. 手机扫码打开拍照页 → 输入学生姓名 → 开始拍摄 → 点“拍一张”或点画面任意处，连拍连传
5. 照片存到 `photos/<姓名>/01.jpg`，序号即页码顺序

> 每次重启程序公网地址会变，重新扫码即可；激活后可用 `卷子拍照.exe -a` 重新输入授权码。

## 开发者用法

```bash
python server.py            # 默认 8000 端口
python server.py 8001       # 指定端口
python server.py -a         # 强制重新输入授权码
```

环境变量 `PAPERSCAN_NO_QR=1` 可关闭自动弹出二维码页（调试用）。

打包（需要把 `cloudflared.exe` 放在同目录）：

```bash
python -m PyInstaller --onefile --console --clean --name 卷子拍照 \
  --add-binary "cloudflared.exe;." --collect-submodules qrcode server.py
```

依赖：`cryptography`（验签）、`qrcode`（二维码）、`pyinstaller`（打包）。

## 授权说明（仅卖家本地使用，不在本仓库）

发码工具与私钥保存在本地 `seller-tools/` 目录，**私钥和发码工具绝不能提交到仓库**。仓库里只有 `server.py` 内置的公钥。

```bash
python 发码.py --mc                        # 查看本机机器码
python 发码.py 张三 1234 02B8-4238-732F     # 发永久买断码
python 发码.py 张三 1234 02B8-4238-732F 30  # 发 30 天有效码
```

授权码格式 `TCHR1.<payload>.<签名>`，payload 含购买者、尾号、机器码、到期日，离线验签，不联网。

## 目录

```
server.py        # 单文件服务（内嵌页面 + 授权校验 + 隧道）
cloudflared.exe  # 隧道程序（打包时内置进 exe，不入库）
photos/          # 照片，按姓名分文件夹（不入库）
```
