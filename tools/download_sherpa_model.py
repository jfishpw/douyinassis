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
    model_dir = os.path.join(dest, 'sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20')
    print('完成。模型目录填：' + model_dir)
    # 防叠字提醒：int8 解码器/连接器在直播音频上会产生大量重复字，程序会自动选非量化的 decoder/joiner
    fp32_dec = [f for f in os.listdir(model_dir) if 'decoder' in f.lower() and 'int8' not in f.lower() and f.endswith('.onnx')]
    if not fp32_dec:
        print('⚠ 警告：模型目录缺少非量化的 decoder（非 int8 的 .onnx）文件！int8 解码器会导致严重叠字，请保留官方完整包解压出来的文件。')
    else:
        print('提示：程序会自动选「int8 编码器 + 非量化(FP32) 解码器/连接器」防叠字。请勿为省空间删掉不带 int8 的 decoder/joiner .onnx 文件！')


if __name__ == '__main__':
    main()
