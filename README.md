# OTA 清理与车机补丁 · PlaidBox 第三方源

适用于 **Tesla INFOZ 2026.26.200.11（x86_64）** 的 PlaidBox L4 伴生应用离线源，使用 GitHub Pages + GitHub Actions 自动打包、ECDSA P-256 签名并发布 `TeslaRepoIndex v2` 静态源。

## 订阅地址

```
https://dan3577.github.io/plaidbox-abox/index.json
```

公钥指纹（SHA-256，首次订阅时核对）：

```
eca6a08c82bd9dde0afa7e53fcfd08fcb1a9fc3772adefd9ee82754c9ab46ef8
```

## 应用内容

`ota.cleaner` v2.1.0（名称「OTA 清理与车机补丁」，启动器标题「OTA & Patches」，L4）：

- **OTA 清理**：只删除当前中控弹窗版本对应的已下载 OTA 固件（`/var/spool/zen-updater`、`/var/spool/updater`），P 档与安装/刷写联锁，删除后复位原厂更新提示；不碰其他版本、地图/游戏包、应用商店与系统分区。
- **固件补丁**（仅适配已安装固件 INFOZ 2026.26.200.11）：9 个开关式特性 / 51 处字节补丁，涉及 `libQtCarGUI`、`libQtCarUtils`、`libQtCarVAPI`；应用前逐条校验原厂字节，固件升级后自动拒绝；支持一键恢复原厂。
  - 智能召唤 1000m 限值、配置变化不自动重启 GUI、加速模式多档位、牵引力控制滑块恒显示、TLSSC 红绿灯停车/绿灯跟随、自动换挡、AP 速度限制、USS 十区显示、FSD 控制权
- **操作记录 / 诊断输出**：左侧菜单分页查看。

## 仓库结构

```
apps/ota.cleaner/                 # 应用源码（tpkg.json / webapp.json / config / http / service / backend / icon）
.github/workflows/publish-repo.yml # 推送到 main 后自动 pack → repo-build → 发布 GitHub Pages
```

推送后 GitHub Actions 会输出：

```
public-repo/
├── index.json          # TeslaRepoIndex v2（含 sha256 / size_bytes / 兼容性 / 下载 URL）
├── index.json.sig      # index.json 的 ECDSA P-256 签名
├── icons/ota.cleaner.png
├── pkgs/ota.cleaner-2.1.0.tpkg.tar.gz
└── COMPATIBILITY.md
```

> 源公钥（`pubkey_ecdsa_p256_pem` / `pubkey_sha256`）内嵌在 `index.json` 的 `repo` 字段中，车机首次订阅时按 TOFU 计算并钉扎指纹。

## 启用步骤（仅首次）

1. 新建公开仓库（例如 `plaidbox-abox`），把本目录推送到 `main` 分支。
2. 仓库 **Settings → Secrets and variables → Actions** 新增 Secret：
   - Name：`REPO_SIGNING_KEY`
   - Value：本地签名私钥 `ota-signing.key` 的完整 PEM 内容（**绝不可提交到仓库**）。
3. 仓库 **Settings → Pages**：Source 选 **GitHub Actions**。
4. 到 **Actions** 手动运行一次 `Build & Publish PlaidBox Signed Repo`（或推送一次触发），等待 Pages 部署完成。
5. 车机 PlaidBox 应用商店 → 源库 → 添加 `https://dan3577.github.io/plaidbox-abox/index.json` 并同步。

## 发版

修改 `apps/ota.cleaner/tpkg.json` 的 `version` 与 `changelog`（同步 `otactl.py` 的 `VERSION`、`config`/`webapp.json` 里的 `?v=` 参数），提交并推送到 `main`，Actions 会自动重新打包签名并上线。同一把私钥必须保持不变，否则已订阅车机会触发 TOFU 公钥指纹拦截。

## 注意

- 仅面向合规场景使用；补丁涉及驾驶/辅助驾驶相关功能改装，风险自担。
- 应用离线包（另一套「Plaidbox离线方案」）与本仓库使用同一把签名密钥，公钥指纹一致。
