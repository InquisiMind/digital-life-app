# 声纹机制通用基准（业界标准数据集）

2026-11-02 zhp 定调："评测不该是录我的定制化逻辑"——机制效果在**公共数据集**
上评测（任何人跑结果一致），录本人只用于实例验收（自己的麦克风/环境/档案）。

## 数据集

**3D-Speaker test**（达摩院，与我们嵌入模型 ERes2NetV2 同源的官方测试集；
218 说话人 × 多设备/多距离/多方言，~1.9 万句 16k wav；文件名自带
`DeviceXX_DistanceYY_DialectZZ` 标签，按 track 分组）：

```bash
curl -L -o test.tar.gz \
  https://speech-lab-share-data.oss-cn-shanghai.aliyuncs.com/3D-Speaker/test.tar.gz
# md5: 45972606dd10d3f7c1c31f27acdfbed7, ~1.2GB
tar -xzf test.tar.gz    # → test/3D_SPK_xxxxx/*.wav
```

参考基线（ERes2NetV2 官方，3D-Speaker）：Cross-Device 6.52% /
Cross-Distance 8.88% / Cross-Dialect 11.3%（EER）。

## 脚本

| 脚本 | 场景 | 2026-11-02 实测结果 |
|---|---|---|
| `mech_bench_clean_enroll.py` | 干净 enroll（近场 3 句注册） | 质心 EER 6.25% ≈ 论文 6.52%（**管线 sanity ✓**）；锚点 7.70% |
| `mech_bench_scenarios.py` | B 多环境 enroll（Device×Distance 各一句）/ C 轻度漂移污染 | B：质心 EER 5.34% vs max 6.03%；max 判定 TAR +2.8pp、FAR 3.8%→6.6%（trade-off，非全面优） |
| `mech_bench_drift.py` | 500 次漂移流冲刷（70% 本人远场+30% 他人） | 两臂 TAR 均 ~95%（**"EMA 冲刷致塌"未能在标准数据复现**） |

用法：`ROOT` 指向解压目录，`.venv/bin/python tools/voice-eval/mech_bench_scenarios.py`。

## 结论（2026-11-02，数据说话）

1. **管线校准通过**：我们的 embed 管线在标准集 EER 与论文同量级——
   ONNX 推理/采样率/余弦判定没装错。
2. **max-over-anchors 判定是 trade-off 不是免费升级**：TAR 优先（注意力门
   场景：误拦用户=没反应，最痛）则选 max；FAR 优先（纯过滤场景）则选均值。
   生产保留 max 的依据=产品痛点在 TAR 端，且下游有说话人标注+模型判断兜底 FAR。
3. **今早 0% 命中的根因修正**：标准数据上冲刷不致塌 → 主嫌是**注册-使用
   域差**（11-01"25 样本仍不命中"早于大量冲刷，佐证注册质量/通道问题）
   + 真实厨房噪声域。**重录注册（多环境念几句）比机制选择更重要**。
4. 收纳门槛 0.60（低置信不动档案）保留——防未来无序写入的防御性正确。
