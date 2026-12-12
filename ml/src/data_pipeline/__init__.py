"""ML-00-D1: MerRec データ取得基盤・共通前処理.

学習・推論は含まない。既定の実行では外部通信・実データ取得を行わない。
パッケージ内は相対 import のみを使い、利用側は ml/ を sys.path に加えて
``import src.data_pipeline`` として読み込む（ml/tests/data_pipeline との名前衝突を避けるため）。
"""
