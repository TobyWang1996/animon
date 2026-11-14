# 第三方来源与使用说明

Animon 自身沿用 [Apache License 2.0](LICENSE)。本包不捆绑第三方源码、模型权重、录音或服务凭据；下表说明依赖来源，不将它们重新授权为本项目许可。

| 组件 / 服务 | 用途 | 官方来源与说明 |
| --- | --- | --- |
| OpenAI Python SDK | 兼容模型接口客户端 | [官方仓库](https://github.com/openai/openai-python)，按随附许可证使用 |
| python-dotenv | 本机环境文件 | [官方仓库](https://github.com/theskumar/python-dotenv)，按随附许可证使用 |
| DeepSeek API | 默认对话及派生分析 | [官方文档](https://api-docs.deepseek.com/)，费用与数据处理依当前条款 |
| FunASR | 本地语音识别 | [官方仓库](https://github.com/modelscope/FunASR)，代码与具体模型许可分别核对 |
| CosyVoice | 本地语音合成 | [官方仓库](https://github.com/QwenAudio/CosyVoice)，模型与子依赖各有条款 |
| edge-tts | 在线语音演示 | [官方仓库](https://github.com/rany2/edge-tts)，库许可与服务授权分别适用 |
| PyTorch / torchaudio | 语音推理 | [官方安装说明](https://pytorch.org/get-started/locally/)，按平台选择并保留许可 |

`requirements-lock.txt` 是原包环境快照，不是完整许可清单或供应链审计。分发容器、依赖或权重时，需核对实际打包内容与通知义务。

## edge-tts 演示约定

本项目保留原版“仅作个人演示，不用于商业部署”的接入约定。它与 Python 库本身的许可证分别适用。原版将限制直接归因为 Microsoft EULA，缺少对应条款出处，本版不作该归因，也不推定已经取得在线服务商业授权。

对外提供语音服务前，请选用有相应授权的服务，核对服务协议、声音权益与模型条款。

## 声音素材

声音名称是服务 / 模型配置，不代表声音素材所有权。参考录音及声纹材料由使用者取得授权，不将他人录音或真实用户资料放入公开贡献。
