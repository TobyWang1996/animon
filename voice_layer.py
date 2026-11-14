"""voice_layer.py — VoiceInput (FunASR) + VoiceOutput (CosyVoice / edge-tts) 实现层

五种模式:
  1. 默认无 --voice 参数      → CLI 文字 IO
  2. --voice-stub            → 协议跑通,不加载模型(快速测试)
  3. --voice                 → 离线 FunASR + CosyVoice
  4. --voice-stream          → 流式 FunASR + CosyVoice(低延迟)
  5. --voice-edge / --voice-stream-edge → 离线/流式 FunASR + edge-tts(童声 demo)

stub / real 都实现 input_layer.InputSource / output_layer.OutputSink 协议。

音频文件保存目录:audio_samples/(参考音频 + 运行时 fallback 录音)
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

from character_layer import CharacterLayer
from output_layer import split_speech_and_actions


# 所有运行时输出的音频文件都进这个目录
AUDIO_DIR = Path(__file__).parent / "audio_samples"
AUDIO_DIR.mkdir(exist_ok=True)


def _drain_keys() -> bool:
    """非阻塞读 + 清空键盘 buffer。任意键按下返回 True。
    仅 Windows;其它系统返回 False(auto 模式只能等回合结束)。
    """
    try:
        import msvcrt
    except ImportError:
        return False
    pressed = False
    while msvcrt.kbhit():
        msvcrt.getch()
        pressed = True
    return pressed


# ============================================================
# 角色 → 音色 映射
# ============================================================
#
# CosyVoice 两种模式:
#   sft        — 使用内置预置音色(无需参考音频):
#                "中文女" / "中文男" / "粤语女" / "粤语男" 等
#   zero_shot  — 用 5-10 秒参考音频做声纹克隆,需要 prompt_wav + prompt_text
#
# 自定义音色:
#   - 只使用已获得声音授权的 5-10s 录音样本
#   - 用 zero_shot 克隆,把 prompt_wav 路径填到下面
# ============================================================

VOICE_PROFILES: dict[str, dict] = {
    "mianmian": {
        # === CosyVoice 配置 ===
        "mode": "sft",                  # sft | zero_shot
        "voice": "中文女",                # SFT 内置音色名
        "prompt_wav": None,             # zero_shot 参考音频路径
        "prompt_text": None,
        "speed": 0.95,
        "description": "柔、慢、温暖",
        # === edge-tts 配置(童声 demo)===
        # 注:晓悠(zh-CN-XiaoyouNeural)已被微软下架,改用 晓伊
        "edge_voice": "zh-CN-XiaoyiNeural",    # 晓伊 · 女 · Lively(最接近童感)
        "edge_rate": "-5%",                    # 稍慢一点更柔
        "edge_pitch": "+0Hz",
    },
    "pengpeng": {
        "mode": "sft",
        "voice": "中文男",
        "prompt_wav": None,
        "prompt_text": None,
        "speed": 1.05,
        "description": "明亮、快、有冲劲",
        "edge_voice": "zh-CN-YunxiaNeural",    # 云夏 · 童男 · 活泼明亮
        "edge_rate": "+5%",                    # 稍快带推进感
        "edge_pitch": "+3Hz",                  # 略高一点更童
    },
}


# ============================================================
# Stub 实现 — 跑通协议,不加载模型
# ============================================================

class StubVoiceInput:
    """模拟麦克风采集 + FunASR 识别。

    实际从 stdin 读文本,但在交互上模拟语音流程,
    打印 ASR 完成标记,验证管线整合性。
    """

    def __init__(self) -> None:
        self._closed = False

    def read(self, prompt: str = "🎤 [stub 模拟语音输入] 请说话: ") -> str:
        try:
            text = input(prompt)
        except (EOFError, KeyboardInterrupt):
            self._closed = True
            return ""
        if not text.strip():
            return ""
        sys.stdout.write(f"   ↳ [模拟 ASR] FunASR 识别完成: 「{text}」\n")
        sys.stdout.flush()
        return text

    def closed(self) -> bool:
        return self._closed


class StubVoiceOutput:
    """模拟扬声器播放 + CosyVoice 合成。

    实际只打印文本,但标注用了哪个音色 + 参数,
    让你看到"如果接了 TTS,这一刻会怎么发声"。
    """

    def __init__(self) -> None:
        self.characters = CharacterLayer()

    def write(self, text: str, character: str) -> None:
        speech, actions = split_speech_and_actions(text)
        profile = VOICE_PROFILES.get(character, {})
        voice = profile.get("voice", "未配置")
        speed = profile.get("speed", 1.0)
        desc = profile.get("description", "")
        name = self.characters.display_name(character)
        for a in actions:
            sys.stdout.write(f"  〔动作〕{a}\n")
        if speech:
            sys.stdout.write(
                f"   ↳ [模拟 TTS] CosyVoice 合成 · 音色={voice} 速度={speed:.2f} ({desc})\n"
            )
            sys.stdout.write(f"🔊 {name}: {speech}\n\n")
        sys.stdout.flush()


# ============================================================
# 真实 FunASR — 麦克风采集 + Paraformer-zh 识别
# ============================================================

class FunASRInput:
    """真实模式:麦克风采集 → FunASR Paraformer-zh → 文本。

    交互:按 Enter 开始,再按 Enter 停止(或 15s 后自动停止)。
    后续可换 Paraformer-streaming 做真流式(首字 <300ms)。
    """

    SAMPLE_RATE = 16000
    MAX_DURATION_S = 15

    def __init__(self, device: str = "cpu"):
        try:
            from funasr import AutoModel
            import sounddevice as sd
            import numpy as np
        except ImportError:
            print(
                "[ERR] 缺少依赖。请安装:\n"
                "    pip install funasr sounddevice numpy",
                file=sys.stderr,
            )
            raise

        self._sd = sd
        self._np = np

        print("[FunASR] 正在加载 Paraformer-zh + VAD + 标点 模型...")
        print("        首次会下载 ~2GB,需要几分钟。")
        self.model = AutoModel(
            model="paraformer-zh",
            vad_model="fsmn-vad",
            punc_model="ct-punc",
            device=device,
            disable_update=True,
        )
        print("[FunASR] 就绪。")
        self._closed = False

    def read(self, prompt: str = "🎤 按 Enter 开始,再按 Enter 停止(或 15s 自停): ") -> str:
        try:
            input(prompt)
        except (EOFError, KeyboardInterrupt):
            self._closed = True
            return ""

        print("    录音中...", end="", flush=True)
        chunks: list = []

        def callback(indata, *_):
            chunks.append(indata.copy())

        import threading
        stop_event = threading.Event()

        def wait_enter():
            try:
                input()
            except EOFError:
                pass
            stop_event.set()

        t = threading.Thread(target=wait_enter, daemon=True)
        t.start()

        with self._sd.InputStream(
            samplerate=self.SAMPLE_RATE,
            channels=1,
            callback=callback,
            dtype="float32",
        ):
            stop_event.wait(timeout=self.MAX_DURATION_S)

        if not chunks:
            print(" (无音频)")
            return ""
        print(" 完成。识别中...", end="", flush=True)

        audio = self._np.concatenate(chunks, axis=0).flatten()
        import time as _t
        t0 = _t.time()
        try:
            result = self.model.generate(input=audio, batch_size_s=300, disable_pbar=True)
            text = result[0].get("text", "").strip() if result else ""
        except Exception as e:
            print(f"\n    [识别失败] {e}")
            return ""

        print(f" 「{text}」  · ASR {_t.time()-t0:.2f}s\n")
        return text

    def closed(self) -> bool:
        return self._closed


# ============================================================
# 真实 FunASR-streaming — 流式识别,延迟 <300ms
# ============================================================

class FunASRStreamingInput:
    """流式 ASR(Paraformer-zh-streaming)。

    特点:
      - 边录边识别,首字延迟 <300ms,而不是说完才识别
      - 简单 RMS 能量阈值做端点检测(后续可换 fsmn-vad streaming)
      - 用户说完静默 ~1.8s(3 个 chunk)自动结束

    Chunk 大小:
      [0,10,5] → 600ms(平衡精度与延迟,默认)
      [0,8,4]  → 480ms(更低延迟,精度略降)
    """

    SAMPLE_RATE = 16000
    CHUNK_SIZE = [0, 10, 5]                     # 600ms / chunk
    ENCODER_LOOK_BACK = 4
    DECODER_LOOK_BACK = 1

    SILENCE_RMS_THRESHOLD = 0.012               # 静音 RMS 阈值(float32 mic input)
    SILENCE_CHUNKS_TO_END = 3                   # 连续 N 个 silent chunk 视为说完
    MAX_RECORD_S = 20                           # 单轮最长

    def __init__(self, device: str = "cpu"):
        try:
            from funasr import AutoModel
            import sounddevice as sd
            import numpy as np
        except ImportError:
            print(
                "[ERR] 缺少依赖。请安装:\n"
                "    pip install funasr sounddevice numpy",
                file=sys.stderr,
            )
            raise

        self._sd = sd
        self._np = np

        print("[FunASR-streaming] 加载 Paraformer-zh-streaming 模型...")
        print("                   首次会下载 ~1GB,需要几分钟。")
        self.model = AutoModel(
            model="paraformer-zh-streaming",
            device=device,
            disable_update=True,
        )
        print("[FunASR-streaming] 就绪(延迟目标 <300ms)。")
        self._closed = False
        self.auto_mode = False           # /auto 切换:True = 连续听说,无需按 Enter

    def read(self, prompt: str = "🎤 按 Enter 开始说话(或直接输入命令): ") -> str:
        if not self.auto_mode:
            try:
                typed = input(prompt)
            except (EOFError, KeyboardInterrupt):
                self._closed = True
                return ""
            # 用户直接打字(命令或文本)→ 不录音,把文字当输入返回
            if typed.strip():
                return typed.strip()
            print("    🎙 录音中,说完静默自动结束...", flush=True)
        else:
            print("    🎙 [auto] 监听中(按任意键回到手动模式)...", flush=True)

        chunk_samples = self.CHUNK_SIZE[1] * 960     # 16000 * 0.6 = 9600
        cache: dict = {}
        accumulated_parts: list[str] = []
        silent_count = 0
        voiced = False                                # 是否已经检测到说话开始

        import queue
        import time
        audio_q: "queue.Queue" = queue.Queue()

        def callback(indata, *_):
            audio_q.put(indata[:, 0].copy())

        print("    录音中,静默自动结束... ", flush=True)
        start_time = time.time()

        with self._sd.InputStream(
            samplerate=self.SAMPLE_RATE,
            channels=1,
            blocksize=chunk_samples,
            callback=callback,
            dtype="float32",
        ):
            while True:
                if time.time() - start_time > self.MAX_RECORD_S:
                    break

                # auto 模式:每个 chunk 周期(<=1s)查一次键盘,立刻中断
                if self.auto_mode and _drain_keys():
                    self.auto_mode = False
                    sys.stdout.write("\r" + " " * 80 + "\r")
                    print("    [auto 模式被中断,回到手动 — 请重新输命令]")
                    return ""

                try:
                    chunk = audio_q.get(timeout=1.0)
                except queue.Empty:
                    continue

                rms = float(self._np.sqrt(self._np.mean(chunk ** 2)))
                is_silent = rms < self.SILENCE_RMS_THRESHOLD

                if not is_silent:
                    voiced = True
                    silent_count = 0
                elif voiced:
                    silent_count += 1

                # 喂给流式模型
                try:
                    res = self.model.generate(
                        input=chunk,
                        cache=cache,
                        is_final=False,
                        chunk_size=self.CHUNK_SIZE,
                        encoder_chunk_look_back=self.ENCODER_LOOK_BACK,
                        decoder_chunk_look_back=self.DECODER_LOOK_BACK,
                        disable_pbar=True,
                    )
                    if res and res[0].get("text"):
                        partial = res[0]["text"]
                        accumulated_parts.append(partial)
                        # 实时显示部分识别(覆盖前一行)
                        sys.stdout.write(f"\r    [partial] {''.join(accumulated_parts)}    ")
                        sys.stdout.flush()
                except Exception as e:
                    print(f"\n    [流式识别异常] {e}")

                # 说完判定
                if voiced and silent_count >= self.SILENCE_CHUNKS_TO_END:
                    # 闭合一次 is_final
                    try:
                        tail = self.model.generate(
                            input=self._np.zeros(chunk_samples, dtype="float32"),
                            cache=cache,
                            is_final=True,
                            chunk_size=self.CHUNK_SIZE,
                            encoder_chunk_look_back=self.ENCODER_LOOK_BACK,
                            decoder_chunk_look_back=self.DECODER_LOOK_BACK,
                            disable_pbar=True,
                        )
                        if tail and tail[0].get("text"):
                            accumulated_parts.append(tail[0]["text"])
                    except Exception:
                        pass
                    break

        elapsed = time.time() - start_time
        text = "".join(accumulated_parts).strip()
        sys.stdout.write("\r" + " " * 80 + "\r")    # 清掉 partial 那一行
        if text:
            print(f"    ✓ 「{text}」  · ASR {elapsed:.2f}s\n")
        else:
            print(f"    (未识别到内容,{elapsed:.2f}s)\n")
        return text

    def closed(self) -> bool:
        return self._closed


# ============================================================
# 真实 CosyVoice — 文字合成 + 扬声器播放
# ============================================================

class CosyVoiceOutput:
    """真实模式:文字 → CosyVoice → 扬声器。

    实测(CPU,Python 3.12,Windows):
      - 模型加载后 RSS ≈ 3.4 GB
      - 合成 RTF ≈ 3.0(CPU 上 3 秒处理 1 秒音频)
      - 22050 Hz 输出
    """

    # CosyVoice 模型在其 clone 根目录下的相对子路径
    _MODEL_SUBPATH = "pretrained_models/CosyVoice-300M-SFT"

    # 跨机器可移植的相对 fallback(当未设 COSYVOICE_HOME 时按顺序找)
    _FALLBACK_DIRS = [
        "pretrained_models/CosyVoice-300M-SFT",          # 模型直接放在项目内
        r"..\CosyVoice\pretrained_models\CosyVoice-300M-SFT",   # CosyVoice clone 在项目旁
        "../CosyVoice/pretrained_models/CosyVoice-300M-SFT",    # 同上(POSIX 斜杠)
    ]

    @classmethod
    def _candidate_dirs(cls) -> list[str]:
        """候选模型目录(按顺序找,第一个存在的胜出)。

        优先级:
          1. 环境变量 COSYVOICE_HOME(指向 CosyVoice clone 根目录)→ 拼上模型子路径
          2. 跨机器相对 fallback
        换电脑只需 set COSYVOICE_HOME,无需改代码。
        """
        import os
        cands: list[str] = []
        home = os.environ.get("COSYVOICE_HOME", "").strip()
        if home:
            from pathlib import Path as _P
            cands.append(str(_P(home) / cls._MODEL_SUBPATH))
        cands.extend(cls._FALLBACK_DIRS)
        return cands

    def __init__(self, model_dir: Optional[str] = None):
        from pathlib import Path

        # 解析模型目录
        candidates = self._candidate_dirs()
        if model_dir is None:
            for c in candidates:
                if Path(c).exists():
                    model_dir = c
                    break
        if model_dir is None or not Path(model_dir).exists():
            print(
                "[ERR] 找不到 CosyVoice 模型目录。\n"
                "    建议设置环境变量 COSYVOICE_HOME 指向 CosyVoice clone 根目录,\n"
                "    或确认下列任一路径存在:\n  "
                + "\n  ".join(candidates),
                file=sys.stderr,
            )
            raise FileNotFoundError("CosyVoice model dir not found")

        # 把 CosyVoice 源码根目录 + Matcha-TTS 加进 sys.path(否则 import 失败)
        cv_root = Path(model_dir).resolve().parent.parent
        for p in [str(cv_root), str(cv_root / "third_party" / "Matcha-TTS")]:
            if p not in sys.path:
                sys.path.insert(0, p)

        try:
            from cosyvoice.cli.cosyvoice import CosyVoice
            import sounddevice as sd
            import soundfile as sf
            import numpy as np
        except ImportError as e:
            print(
                f"[ERR] CosyVoice 依赖缺失: {e}\n"
                "    请确认已运行 pip install -r requirements-inference.txt",
                file=sys.stderr,
            )
            raise

        self._sd = sd
        self._sf = sf
        self._np = np

        print(f"[CosyVoice] 加载模型 {model_dir}(首次 ~30s)...")
        # load_jit/load_trt/fp16 在 CPU 上会被自动禁用,这里显式 False 静默之
        self.engine = CosyVoice(
            model_dir, load_jit=False, load_trt=False, fp16=False,
        )
        self.sample_rate = self.engine.sample_rate
        print(f"[CosyVoice] 就绪。采样率 {self.sample_rate} Hz。")

        self.characters = CharacterLayer()
        self._zs_cache: dict = {}

    def write(self, text: str, character: str) -> None:
        if not text.strip():
            return
        speech, actions = split_speech_and_actions(text)
        profile = VOICE_PROFILES.get(character, VOICE_PROFILES["mianmian"])
        name = self.characters.display_name(character)
        for a in actions:
            print(f"  〔动作〕{a}")
        if not speech:
            return
        print(f"🔊 {name}: {speech}")

        try:
            if profile["mode"] == "zero_shot":
                audio = self._synth_zero_shot(speech, profile, character)
            else:
                audio = self._synth_sft(speech, profile)
        except Exception as e:
            print(f"    [合成失败] {e}")
            return

        if audio is None or len(audio) == 0:
            return

        try:
            self._sd.play(audio, samplerate=self.sample_rate)
            self._sd.wait()
        except Exception as e:
            print(f"    [播放失败,改写文件兜底] {e}")
            fallback = AUDIO_DIR / f"_last_reply_{character}.wav"
            try:
                self._sf.write(str(fallback), audio, self.sample_rate)
                print(f"    已保存到 {fallback}(请手动播放)")
            except Exception as ee:
                print(f"    保存也失败: {ee}")

    def _to_audio(self, wav) -> "object":
        """把 CosyVoice 输出(torch.Tensor [1,N])转 numpy 1D。"""
        if hasattr(wav, "numpy"):
            return wav.numpy().squeeze()
        return self._np.asarray(wav).squeeze()

    def _synth_sft(self, text, profile):
        outs = list(self.engine.inference_sft(text, profile["voice"], stream=False))
        if not outs:
            return None
        return self._to_audio(outs[0]["tts_speech"])

    def _synth_zero_shot(self, text, profile, character):
        from cosyvoice.utils.file_utils import load_wav
        if character not in self._zs_cache:
            self._zs_cache[character] = load_wav(profile["prompt_wav"], 16000)
        prompt_speech = self._zs_cache[character]
        outs = list(self.engine.inference_zero_shot(
            text, profile["prompt_text"], prompt_speech, stream=False))
        if not outs:
            return None
        return self._to_audio(outs[0]["tts_speech"])


# ============================================================
# Edge-TTS — 微软 Edge TTS (童声 demo,仅限演示,禁止商用)
# ============================================================

class EdgeTTSOutput:
    """文字 → edge-tts → 扬声器。

    特点:
      - 微软训练的中文童声音色(zh-CN-XiaoyouNeural 童女 / zh-CN-YunxiaNeural 童男)
      - 云端 API,本地内存占用 ~0,延迟 ~500ms-1s
      - 本项目接入约定:仅限个人演示,不用于商业部署;库许可与服务条款分别适用

    输出 mp3 字节流,优先尝试 soundfile 内存解码 + sounddevice 播放,
    否则 fallback 到 Windows MCI 播放临时文件。
    """

    def __init__(self):
        try:
            import edge_tts
            import asyncio
            import sounddevice as sd
            import soundfile as sf
            import numpy as np
        except ImportError as e:
            print(f"[ERR] edge-tts 依赖缺失:{e}\n    pip install edge-tts", file=sys.stderr)
            raise

        # Windows 上 IPv6 路由偶尔不通(连 speech.platform.bing.com:443 时 TLS reset)
        # 强制 getaddrinfo 优先返回 IPv4,避免 aiohttp 卡在 IPv6
        self._force_ipv4_for_edge_endpoints()

        self._edge_tts = edge_tts
        self._asyncio = asyncio
        self._sd = sd
        self._sf = sf
        self._np = np
        self.characters = CharacterLayer()
        print("[edge-tts] 就绪(童声 demo · 仅限演示,禁止商用)。")

    @staticmethod
    def _force_ipv4_for_edge_endpoints() -> None:
        """Monkey-patch socket.getaddrinfo 让 edge-tts 用的 host 走 IPv4。

        只过滤掉 IPv6 结果,不影响 IPv4 流量。其它 Animon 调用(如 DeepSeek API)
        也走 IPv4,但 DeepSeek 同样支持 IPv4,无副作用。
        """
        import socket
        if getattr(socket, "_animon_ipv4_patched", False):
            return
        orig = socket.getaddrinfo

        def force_ipv4(*args, **kwargs):
            results = orig(*args, **kwargs)
            v4 = [r for r in results if r[0] == socket.AF_INET]
            return v4 if v4 else results

        socket.getaddrinfo = force_ipv4
        socket._animon_ipv4_patched = True

    def write(self, text: str, character: str) -> None:
        if not text.strip():
            return
        speech, actions = split_speech_and_actions(text)
        profile = VOICE_PROFILES.get(character, VOICE_PROFILES["mianmian"])
        name = self.characters.display_name(character)
        voice = profile.get("edge_voice", "zh-CN-XiaoxiaoNeural")
        rate = profile.get("edge_rate", "+0%")
        pitch = profile.get("edge_pitch", "+0Hz")

        for a in actions:
            print(f"  〔动作〕{a}")
        if not speech:
            return
        print(f"🔊 {name}: {speech}")

        try:
            mp3 = self._synthesize(speech, voice, rate, pitch)
        except Exception as e:
            print(f"    [合成失败] {e}")
            return

        if not mp3:
            print("    [edge-tts 返回空音频]")
            return

        self._play_mp3(mp3, character)

    def _synthesize(self, text: str, voice: str, rate: str, pitch: str) -> bytes:
        async def _go():
            comm = self._edge_tts.Communicate(text, voice, rate=rate, pitch=pitch)
            data = b""
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    data += chunk["data"]
            return data
        return self._asyncio.run(_go())

    def _play_mp3(self, mp3_bytes: bytes, character: str) -> None:
        # 优先:内存解码 + sounddevice(无需临时文件)
        import io
        try:
            data, sr = self._sf.read(io.BytesIO(mp3_bytes))
            self._sd.play(data, samplerate=sr)
            self._sd.wait()
            return
        except Exception as e:
            # libsndfile 不支持 mp3 或解码失败,走文件 + MCI fallback
            print(f"    [in-memory mp3 解码失败,fallback to Windows MCI: {type(e).__name__}]")

        # Fallback:写临时文件 + Windows MCI 播放
        import tempfile
        import os
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
                f.write(mp3_bytes)
                tmp = f.name
            self._play_via_mci(tmp)
        except Exception as e:
            print(f"    [播放失败] {e}")
            fallback = AUDIO_DIR / f"_last_reply_{character}.mp3"
            try:
                with fallback.open("wb") as f:
                    f.write(mp3_bytes)
                print(f"    已保存到 {fallback}(请手动播放)")
            except Exception:
                pass
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except Exception:
                    pass

    @staticmethod
    def _play_via_mci(path: str) -> None:
        """用 Windows MCI 同步播放 mp3,无额外依赖。"""
        import ctypes
        mci = ctypes.windll.winmm.mciSendStringW
        alias = "animon_edge_mp3"
        # 先确保 alias 没被占用
        mci(f"close {alias}", None, 0, None)
        commands = [
            f'open "{path}" type mpegvideo alias {alias}',
            f"play {alias} wait",
            f"close {alias}",
        ]
        for cmd in commands:
            ret = mci(cmd, None, 0, None)
            if ret != 0:
                buf = ctypes.create_unicode_buffer(256)
                ctypes.windll.winmm.mciGetErrorStringW(ret, buf, 256)
                raise RuntimeError(f"MCI failed [{cmd}]: {buf.value}")


# ============================================================
# 工厂
# ============================================================

def build_voice_io(mode: str = "stub"):
    """根据 mode 返回 (InputSource, OutputSink) 对。

    mode:
      "stub"                  → 不加载模型,跑通协议(测试用)
      "real"                  → 离线 FunASR + CosyVoice
      "real_streaming"        → 流式 FunASR(低延迟)+ CosyVoice
      "edge"                  → 离线 FunASR + edge-tts(童声 demo,仅限演示,禁止商用)
      "edge_streaming"        → 流式 FunASR + edge-tts(童声 demo,仅限演示,禁止商用)
    """
    if mode == "stub":
        return StubVoiceInput(), StubVoiceOutput()
    if mode == "real":
        return FunASRInput(), CosyVoiceOutput()
    if mode == "real_streaming":
        return FunASRStreamingInput(), CosyVoiceOutput()
    if mode == "edge":
        return FunASRInput(), EdgeTTSOutput()
    if mode == "edge_streaming":
        return FunASRStreamingInput(), EdgeTTSOutput()
    raise ValueError(
        f"未知 voice mode: {mode}"
        "(应为 stub / real / real_streaming / edge / edge_streaming)"
    )
