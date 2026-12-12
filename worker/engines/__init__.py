from .base import EngineAdapter
from .dialogue_engine import DialogueEngine
from .pureframe_engine import PureFrameEngine
from .subtitle_engine import SubtitleEngine
from .verify_engine import VerifyEngine
from .vlm_engine import VLMEngine
from .whisper_engine import WhisperEngine

ENGINES: dict[str, EngineAdapter] = {
    engine.name: engine
    for engine in [VLMEngine(), SubtitleEngine(), PureFrameEngine(), WhisperEngine(), VerifyEngine(), DialogueEngine()]
}

__all__ = [
    "ENGINES",
    "DialogueEngine",
    "EngineAdapter",
    "PureFrameEngine",
    "SubtitleEngine",
    "VerifyEngine",
    "VLMEngine",
    "WhisperEngine",
]
