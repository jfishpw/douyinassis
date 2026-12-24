# -*- coding: utf-8 -*-
"""下载并解压 sherpa-onnx 中英双语流式模型（约 490MB 压缩包，解压后含 int8 / 非 int8 两套）。

用法：
  python download_sherpa_model.py [目标目录，默认 ./models]
"""
import os
import sys
import tarfile

import requests

MODEL_URL = (
    'https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/'
    'sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20.tar.bz2'
)


def main():
    dest = sys.argv[1] if len(sys.argv) > 1 else os.path.join('models')
    os.makedirs(dest, exist_ok=True)
    tar_path = os.path.join(dest, 'sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20.tar.bz2')
    if not os.path.exists(tar_path) or os.path.getsize(tar_path) < 100 * 1024 * 1024:
        print(f'下载模型中（约 490MB，请耐心等）-> {MODEL_URL}')
        with requests.get(MODEL_URL, stream=True, timeout=60) as r:
            r.raise_for_status()
            with open(tar_path, 'wb') as f:
                for chunk in r.iter_content(chunk_size=1024 * 256):
                    if chunk:
                        f.write(chunk)
    else:
        print('压缩包已存在，跳过下载')
    print('解压中…')
    with tarfile.open(tar_path) as tf:
        tf.extractall(dest)
    print('完成。模型目录填：' + os.path.join(dest, 'sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20'))


if __name__ == '__main__':
    main()
