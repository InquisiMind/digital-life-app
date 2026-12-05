#!/bin/bash
# Digital Life · mac 产物稳定签名（2026-11-14）
#
# 病根：tauri 默认 ad-hoc 签名每次构建身份都变（signed identifier hash 随内容），
# TCC 把每次新包都当新应用——屏幕录制/辅助功能授权每次升级作废，zhp 要重新去
# 系统设置勾一遍（2026-11-14 实证：今早给 1.5.25 开的权限，装 1.5.26 即失效）。
#
# 根修：DigitalLifeLocal 自签代码签名证书——designated requirement 绑证书身份，
# 跨构建稳定 → 授权一次，升级永久生效。
#
# 用法：bash sign-app.sh "path/to/Digital Life.app"   （build 完跑一次；幂等）
set -euo pipefail
APP="${1:?app path}"
CERT="DigitalLifeLocal"

if ! security find-certificate -c "$CERT" >/dev/null 2>&1; then
    echo "── 首次：创建 $CERT 自签代码签名证书（login keychain）──"
    work="$(mktemp -d)"
    cat > "$work/dl.cnf" <<'EOF'
[req]
distinguished_name = dn
x509_extensions = v3
prompt = no
[dn]
CN = DigitalLifeLocal
O = InquisiMind
[v3]
keyUsage = digitalSignature
extendedKeyUsage = codeSigning, 1.2.840.113635.100.6.1.13
basicConstraints = CA:false
subjectKeyIdentifier = hash
EOF
    openssl req -x509 -newkey rsa:2048 -nodes \
        -keyout "$work/key.pem" -out "$work/cert.pem" \
        -days 3650 -config "$work/dl.cnf"
    openssl pkcs12 -export -out "$work/dl.p12" -inkey "$work/key.pem" \
        -in "$work/cert.pem" -password pass:dltmp1234
    # -T 预授权 codesign 用此私钥（免得每次签名弹钥匙串访问框）
    security import "$work/dl.p12" -k "$HOME/Library/Keychains/login.keychain-db" \
        -P dltmp1234 -T /usr/bin/codesign
    # 用户域 codeSign 信任（本机自签，不外发；公开分发仍走 Developer ID）
    security add-trusted-cert -p codeSign \
        -k "$HOME/Library/Keychains/login.keychain-db" "$work/cert.pem"
    rm -rf "$work"
    echo "  证书就绪"
else
    echo "── 证书 $CERT 已在钥匙串 ──"
fi

echo "── 重签 ${APP}（${CERT}）──"
codesign --force --deep --sign "$CERT" "$APP"
codesign --verify --deep --strict "$APP"
codesign -dv "$APP" 2>&1 | grep -E "Authority|Identifier"
echo "✅ 稳定签名完成——TCC 授权跨升级保持"
