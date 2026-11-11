#!/bin/bash
# [已退役] 旧引擎打包产线（.venv 进 resources/engine）已被 M1 全本地架构替代。
# 新产线：package-local.sh（runtime/deps/engine/apps-template/config-template 五件套，
# tauri bundle.resources 映射进 Contents/Resources）。此文件只做转发，防止误用旧流程。
echo "⚠️  package-engine.sh 已退役（旧云端 .venv 产线）→ 转发到 package-local.sh"
exec "$(dirname "$0")/package-local.sh" "$@"
