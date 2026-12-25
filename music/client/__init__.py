"""Flow Music 异步 HTTP 客户端子包。"""

from ._base import DEFAULT_MUSIC_MODEL, UPLOAD_AUDIO_INSTRUCTIONS
from ._clips import ClipsMixin
from ._ingredients import IngredientsMixin
from ._producer import ProducerMixin
from ._video import VideoMixin


class FlowMusicClient(ProducerMixin, ClipsMixin, IngredientsMixin, VideoMixin):
    """无浏览器纯异步 HTTP 客户端，调用 www.flowmusic.app/__api。"""


__all__ = [
    "DEFAULT_MUSIC_MODEL",
    "UPLOAD_AUDIO_INSTRUCTIONS",
    "FlowMusicClient",
]
