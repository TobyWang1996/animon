# 可选语音配置

先完成 [README](../README.md) 的文字模式，再配置音频设备、系统依赖与模型。识别和合成可在本地运行，对话生成默认仍需 API。

## 模式

| 参数 | 识别 | 合成 | 说明 |
| --- | --- | --- | --- |
| `--voice-stub` | 模拟 | 模拟 | 不加载语音模型，仍需对话模型配置 |
| `--voice-edge` | FunASR 整句 | edge-tts 在线 | 个人演示接入 |
| `--voice-stream-edge` | FunASR 流式 | edge-tts 在线 | 个人演示接入 |
| `--voice` | FunASR 整句 | CosyVoice 本地 | 需源码与模型 |
| `--voice-stream` | FunASR 流式 | CosyVoice 本地 | 需源码与模型 |

一次只选一个模式。流式模式通常按 Enter 开始采集，静音后结束；`/auto` 切换连续听说。延迟取决于硬件、网络和服务负载，不承诺固定数值。

## FunASR + edge-tts

在文字模式虚拟环境中安装：

```bash
python -m pip install -r requirements-voice.txt
python -m pip install edge-tts soundfile
python animon.py --voice-stream-edge -c mianmian -u alice
```

Windows PowerShell 可将 `python` 换成 `.\.venv\Scripts\python.exe`。按 [FunASR 官方说明](https://github.com/modelscope/FunASR)安装适合平台的 PyTorch / torchaudio 与系统依赖。首次运行可能下载模型，需额外磁盘空间。

edge-tts 会向在线服务发送文本。本项目演示接入保留不用于商业部署的约定；库许可与服务条款分别适用，见[第三方说明](../THIRD_PARTY_NOTICES.md)。

## CosyVoice

当前代码使用 `CosyVoice` 类与 `CosyVoice-300M-SFT`，不是任意新一代模型的通用加载器。

1. 按 [CosyVoice 官方仓库](https://github.com/QwenAudio/CosyVoice)选择支持该模型的源码及依赖版本，克隆时保留子模块：

   ```bash
   git clone --recursive https://github.com/QwenAudio/CosyVoice.git
   ```

2. 按所选版本的说明安装依赖、下载模型，形成 `CosyVoice/pretrained_models/CosyVoice-300M-SFT/`。
3. 在本机 `.env` 中设置 `COSYVOICE_HOME` 为源码根目录。
4. 运行 `python animon.py --voice-stream -c mianmian -u alice`。

### 原包的 Windows 环境快照

`requirements-lock.txt` 保留原包记录的 Python 3.12 / Windows / CUDA 12.1 版本快照；没有哈希校验，也未固定 CosyVoice 源码提交。本轮未重新安装整套语音环境。

原包环境的参考命令如下，实际仍需处理平台和依赖冲突：

```bash
conda create -y -n animon python=3.12
conda install -y -n animon -c conda-forge pynini
conda activate animon
python -m pip install torch==2.3.1 torchaudio==2.3.1 --index-url https://download.pytorch.org/whl/cu121
python -m pip install -r requirements-lock.txt
```

CPU、macOS 或其他 CUDA 环境按各项目官方说明安装，不照搬此快照。

## 排查与数据

- 下载 / 加载失败：检查网络、磁盘空间及对应版本说明。
- 找不到 CosyVoice：确认源码根目录和模型子目录均正确。
- 无输入 / 播放失败：检查系统授权、默认设备、PortAudio / libsndfile 等依赖。
- edge-tts 失效：检查网络和服务当前音色，在线接口可能变化。
- 播放失败时可能将回复音频写入 `audio_samples/`，不要提交这些文件。

参考录音需取得声音授权。本包不包含录音、声纹样本或权重；本次未做真实音频设备或 GPU 验证。
