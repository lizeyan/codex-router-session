#!/usr/bin/env bash
# 构建并 ad-hoc 签名 Codex Router 原生 macOS .app Bundle（支持 UNUserNotificationCenter 常规通知）
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUST_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
DIST_DIR="${RUST_DIR}/dist"
APP_NAME="Codex Router"
APP_DIR="${DIST_DIR}/${APP_NAME}.app"
CONTENTS_DIR="${APP_DIR}/Contents"
MACOS_DIR="${CONTENTS_DIR}/MacOS"
RESOURCES_DIR="${CONTENTS_DIR}/Resources"

echo "==> [1/4] 编译 Rust Workspace (release)..."
cd "${RUST_DIR}"
cargo build --release --workspace

echo "==> [2/4] 组装 macOS Bundle 目录结构..."
mkdir -p "${MACOS_DIR}" "${RESOURCES_DIR}"

cp "${RUST_DIR}/target/release/codex-router" "${MACOS_DIR}/codex-router"
cp "${RUST_DIR}/target/release/codex-router-cli" "${MACOS_DIR}/codex-router-cli"
chmod +x "${MACOS_DIR}/codex-router" "${MACOS_DIR}/codex-router-cli"

cat > "${CONTENTS_DIR}/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleDevelopmentRegion</key>
    <string>zh_CN</string>
    <key>CFBundleDisplayName</key>
    <string>Codex Router</string>
    <key>CFBundleExecutable</key>
    <string>codex-router</string>
    <key>CFBundleIconFile</key>
    <string>AppIcon</string>
    <key>CFBundleIdentifier</key>
    <string>com.codex.router</string>
    <key>CFBundleInfoDictionaryVersion</key>
    <string>6.0</string>
    <key>CFBundleName</key>
    <string>Codex Router</string>
    <key>CFBundlePackageType</key>
    <string>APPL</string>
    <key>CFBundleShortVersionString</key>
    <string>0.2.0</string>
    <key>CFBundleVersion</key>
    <string>2</string>
    <key>LSMinimumSystemVersion</key>
    <string>13.0</string>
    <key>NSHighResolutionCapable</key>
    <true/>
    <key>NSSupportsAutomaticGraphicsSwitching</key>
    <true/>
    <key>NSUserNotificationAlertStyle</key>
    <string>banner</string>
</dict>
</plist>
PLIST

echo "==> [3/4] 生成 AppIcon.icns..."
TMP_ICON_DIR="$(mktemp -d)"
trap 'python3 -c "import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)" "${TMP_ICON_DIR}"' EXIT
BASE_PNG="${TMP_ICON_DIR}/icon_base.png"
ICONSET_DIR="${TMP_ICON_DIR}/AppIcon.iconset"
mkdir -p "${ICONSET_DIR}"

# 使用纯标准库生成 macOS 圆角极简路由中枢图标（无需第三方 Python 依赖）
python3 - "${BASE_PNG}" <<'PY'
import math
import struct
import sys
import zlib

SIZE = 512
CENTER = SIZE / 2.0

def make_png(path: str) -> None:
    rows = []
    pad = 40.0
    rad = 110.0
    # 四个外围节点与中心枢纽坐标
    nodes = [
        (CENTER, CENTER, 36.0),
        (158.0, 168.0, 22.0),
        (354.0, 168.0, 22.0),
        (158.0, 348.0, 22.0),
        (354.0, 348.0, 22.0),
    ]
    edges = [
        (nodes[0], nodes[1]),
        (nodes[0], nodes[2]),
        (nodes[0], nodes[3]),
        (nodes[0], nodes[4]),
    ]

    def dist_seg(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
        vx, vy = bx - ax, by - ay
        wx, wy = px - ax, py - ay
        c1 = vx * wx + vy * wy
        if c1 <= 0.0:
            return math.hypot(px - ax, py - ay)
        c2 = vx * vx + vy * vy
        if c2 <= c1:
            return math.hypot(px - bx, py - by)
        t = c1 / c2
        return math.hypot(px - (ax + t * vx), py - (ay + t * vy))

    for y in range(SIZE):
        row = bytearray([0])
        ty = y / float(SIZE - 1)
        for x in range(SIZE):
            tx = x / float(SIZE - 1)
            # 圆角矩形 SDF
            dx = max(abs(x - CENTER) - (CENTER - pad - rad), 0.0)
            dy = max(abs(y - CENTER) - (CENTER - pad - rad), 0.0)
            sdf = math.hypot(dx, dy) - rad
            if sdf > 1.5:
                row.extend((0, 0, 0, 0))
                continue
            alpha = 1.0 if sdf < -1.5 else max(0.0, min(1.0, (1.5 - sdf) / 3.0))

            # 深海蓝到靛蓝柔和渐变底色
            bg_r = 24.0 + 38.0 * tx + 18.0 * (1.0 - ty)
            bg_g = 62.0 + 48.0 * (1.0 - ty)
            bg_b = 178.0 + 62.0 * (1.0 - ty) + 12.0 * tx

            # 路由连接线
            line_alpha = 0.0
            for n1, n2 in edges:
                d = dist_seg(x, y, n1[0], n1[1], n2[0], n2[1])
                if d < 10.5:
                    line_alpha = max(line_alpha, max(0.0, min(1.0, (10.5 - d) / 2.5)) * 0.72)

            # 节点圆形（含右上角琥珀/红状态微点缀）
            fg_r, fg_g, fg_b, fg_a = 255.0, 255.0, 255.0, line_alpha
            for idx, (nx, ny, nr) in enumerate(nodes):
                d = math.hypot(x - nx, y - ny)
                if d < nr + 2.0:
                    na = max(0.0, min(1.0, (nr + 2.0 - d) / 2.5))
                    if na > fg_a:
                        fg_a = na
                        if idx == 2:
                            fg_r, fg_g, fg_b = 251.0, 191.0, 36.0
                        else:
                            fg_r, fg_g, fg_b = 255.0, 255.0, 255.0

            r = int(round(bg_r * (1.0 - fg_a) + fg_r * fg_a))
            g = int(round(bg_g * (1.0 - fg_a) + fg_g * fg_a))
            b = int(round(bg_b * (1.0 - fg_a) + fg_b * fg_a))
            a = int(round(255.0 * alpha))
            row.extend((min(255, r), min(255, g), min(255, b), min(255, a)))
        rows.append(bytes(row))

    raw = b"".join(rows)
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", SIZE, SIZE, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(png)

make_png(sys.argv[1])
PY

for sz in 16 32 128 256 512; do
    sips -z "${sz}" "${sz}" "${BASE_PNG}" --out "${ICONSET_DIR}/icon_${sz}x${sz}.png" >/dev/null
    sz2=$((sz * 2))
    sips -z "${sz2}" "${sz2}" "${BASE_PNG}" --out "${ICONSET_DIR}/icon_${sz}x${sz}@2x.png" >/dev/null
done
iconutil -c icns "${ICONSET_DIR}" -o "${RESOURCES_DIR}/AppIcon.icns"

echo "==> [4/4] 执行 macOS 代码签名并校验..."
SIGN_IDENTITY="${CODEX_ROUTER_SIGN_IDENTITY:-}"
if [ -z "${SIGN_IDENTITY}" ]; then
    if security find-identity -v -p codesigning 2>/dev/null | grep -Fq "\"Codex Router Local Signing\""; then
        SIGN_IDENTITY="Codex Router Local Signing"
    else
        SIGN_IDENTITY="-"
    fi
fi
if [ "${SIGN_IDENTITY}" = "-" ]; then
    echo "   使用 ad-hoc 签名（如需跨重打包保持稳定 CDHash，可在钥匙串新建自签代码签名证书 \"Codex Router Local Signing\" 或设置 CODEX_ROUTER_SIGN_IDENTITY）"
else
    echo "   使用签名证书: ${SIGN_IDENTITY}"
fi
codesign --force --deep --sign "${SIGN_IDENTITY}" "${APP_DIR}"
codesign --verify --deep --strict "${APP_DIR}"

echo "✅ 已构建完成: ${APP_DIR}"
echo "   双击或运行: open \"${APP_DIR}\""
