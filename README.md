# 一句成片 · MiniMax-H3（Windows 桌面版）

## [点此直接下载 Windows 完整版（一句成片-MiniMax-H3.exe）](https://github.com/batai1222/one-line-video-h3/releases/download/v1.0.0/One-Line-Video-MiniMax-H3.exe)

面向共享 ComfyUI **MiniMax-H3** GPU 服务器的开箱即用 Windows 客户端。无需安装 Python，无需看懂 ComfyUI 节点——下载一个 `.exe`，填好服务器地址和密钥就能直接一句话生成视频。

---

## 连接与使用

1. 点击上方的下载链接，保存 `One-Line-Video-MiniMax-H3.exe` 到电脑上。
2. 双击运行（支持 Windows 10 / 11 64 位，免安装）。
3. 首次打开点击右上角 **「连接设置」**：
   - 填入你拿到的 **服务器地址**、**用户名** 和 **密钥 / 密码**；
   - 点击 **「连接」**。如需保存密钥，可勾选 **「用 Windows 加密记住密钥」**。
4. 写一句话描述画面，点 **「生成视频」** 即可（密码仅通过 Windows DPAPI 加密存在你本机，下次打开直接用）。

如系统提示缺少 WebView2，请安装 [Microsoft Edge WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/#download) 后重新打开程序。

> 本仓库和发布包中**不包含任何服务器地址、端口、账号或密钥**，需自行填写管理员提供的连接信息。

---

## 主要功能

- **文 / 首尾帧生视频（`fl2va`）**：纯文本生成，或拖入 / `Ctrl+V` 粘贴首尾帧图片；支持「按首帧自动匹配画幅」。
- **多图参考生视频（`ref2va`）**：服务器装有参考模型时自动解锁，支持 1–9 张参考图，点标签一键插入 `<Picture N>` 保持角色一致。
- **主界面直调高频参数**：画幅（横屏 / 竖屏 / 方形 / 高清 / 自定义）、时长（5s / 10s / 15s）、同步声音开关直接摆在首页，并自带参数冲突提醒与 `?` 悬停解释。
- **实时步数进度**：内置 WebSocket 实时追踪加载模型、采样步数（如 `12/20 步 · 60%`）、解码与封装，支持重启软件后自动接管仍在跑的任务。
- **任务中心与本地管理**：支持连续提交多条任务、取消排队 / 中断生成、删除记录、一键复制提示词与复用全部参数；成片自动保存到 `视频\一句成片`，可一键下载到桌面或自定义目录并在资源管理器中定位。

---

## 自行从源码运行或重新打包（可选）

仅面向想自己改代码的开发者，普通用户直接去 [Releases](../../releases/latest) 下载 `.exe` 即可。

```powershell
# 运行源码（需 Python 3.11+）
pip install -r requirements.txt
python src\desktop.py

# 重新打包单文件 EXE
pip install -r requirements-build.txt
.\build.ps1
```

## 开源协议

[MIT License](LICENSE)
