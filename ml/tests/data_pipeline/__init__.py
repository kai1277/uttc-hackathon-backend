"""ML-00-D1 データパイプラインの回帰テスト（外部通信なし、合成データのみ）.

ml/ を sys.path に加え、``src.data_pipeline`` として読み込む。
"""

import sys
from pathlib import Path

ML_ROOT = Path(__file__).resolve().parents[2]
if str(ML_ROOT) not in sys.path:
    sys.path.insert(0, str(ML_ROOT))
