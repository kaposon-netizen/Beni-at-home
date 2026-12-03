# Beni 遥控 · Beni Remote

这个 Android 客户端用于预览 Beni 的镜头、控制底盘和云台、切换机身姿态、拍摄和喊话。Mac 负责设备连接和授权。进入「AI 功能 → 配件」生成配对码，再在遥控器中输入。只有受配对授权的接口会转发给客户端。

### 在 Mac 安装

1. 先运行项目根目录的 `Install-Beni.command`。将 Mac 和遥控器连到同一个家庭网络。
2. 双击 `Install-Beni-Remote.command`。向导会用 Mac 的 Bonjour 名称配置 HTTPS 网关、生成本家庭的遥控 APK，并检查网关是否可用。如果需要，按屏幕提示接受 Android 工具许可。可以选择安装到已授权的 USB 遥控器，或将生成的 APK 安装到遥控器。
3. 打开 Beni 遥控器，在「更多 → 配对设置」输入控制台「AI 功能 → 配件」生成的一次性配对码。先看 Mac 是否在线，再看 Beni 的连接状态。

路由器重新分配 Mac 的 IP 后，遥控器通过同一 `.local` 名称连接。旧版固定 IP 遥控器首次迁移时需运行一次向导更新 App。Mac 更名、证书更换或迁移到另一台 Mac 时也需要重新运行。两端应在允许设备互访及 Bonjour 的网络；如果正在使用访客 Wi-Fi，请改用同一家庭局域网。家庭专用 APK 保存在 `~/Library/Application Support/Beni@home/Remote/Beni-Remote.apk`。私有签名文件须留在 Mac，以便以后覆盖升级。

This Android client provides Beni camera preview, drive and gimbal controls, posture controls, photography and push-to-talk. Generate a one-time code in **AI features → Accessories** on the Mac and enter it on the remote. The gateway grants access only to paired remote functions.

### Install from a Mac

1. Run `Install-Beni.command` in the project root. Put the Mac and handheld on the same home network.
2. Double-click `Install-Beni-Remote.command`. The installer configures HTTPS using the Mac’s Bonjour name, builds a household-specific APK, and checks the gateway. Accept the Android tool licenses if prompted. Install to an authorized USB handheld when offered, or install the generated APK on the handheld.
3. Open Beni Remote. Under **More → Pairing**, enter the one-time code from **AI features → Accessories** in the console. The status strip shows the Mac and robot connections separately.

The same `.local` name resolves after DHCP assigns the Mac a new IP. Run the remote installer once to migrate an older IP-based client. Run it again if you rename or replace the Mac or renew its certificate. Both devices need a network that permits Bonjour and peer connections. Guest Wi-Fi with client isolation will prevent discovery. The APK is saved at `~/Library/Application Support/Beni@home/Remote/Beni-Remote.apk`. Keep the private signing file on the Mac for future upgrades.
