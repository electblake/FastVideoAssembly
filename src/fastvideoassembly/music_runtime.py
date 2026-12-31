"""Install the isolated CUDA runtime and download classification models."""

import json
import subprocess
import sys
from pathlib import Path

from platformdirs import user_cache_path, user_data_path

from . import APP_NAME
from .classification import CPU_MODEL_FILES, GPU_MODEL_ID, MODEL_ID, cpu_model_directory


def model_cache_path():
    return user_cache_path(APP_NAME, appauthor=False) / "huggingface" / "hub"


def gpu_runtime_path():
    return user_data_path(APP_NAME, appauthor=False) / "runtimes" / "music-cu130"


def install_gpu_dependencies():
    runtime = gpu_runtime_path()
    subprocess.run([sys.executable, "-m", "uv", "venv", "--allow-existing",
                    "--python", sys.executable, str(runtime)],
                   check=True, creationflags=subprocess.CREATE_NO_WINDOW)
    python = runtime / "Scripts" / "python.exe"
    subprocess.run([
        sys.executable, "-m", "uv", "pip", "install", "--python", str(python),
        "--torch-backend", "cu130", "torch>=2.14.1", "transformers>=5.20.2",
        "huggingface-hub>=2.3.0", "numpy>=2.5.4", "python-ffmpeg>=2.0.12",
    ], check=True, creationflags=subprocess.CREATE_NO_WINDOW)
    subprocess.run([str(python), "-c",
                    "import torch; torch.cuda.init(); print('CUDA ready:', torch.cuda.get_device_name(0))"],
                   check=True, creationflags=subprocess.CREATE_NO_WINDOW)


def download_model(device):
    from huggingface_hub import snapshot_download
    from tqdm import tqdm

    class ActivityProgress(tqdm):
        def display(self, msg=None, pos=None):
            if self.unit == "B":
                if self.n:
                    print(f"{self.desc.rstrip(': ')}: {self.n / 1048576:.1f} MiB", flush=True)
            else:
                print(f"Model files: {self.n}/{self.total}", flush=True)

    cache = model_cache_path()
    destination = cache if device == "cuda" else cpu_model_directory(cache)
    print(f"Download destination: {destination}", flush=True)
    if device == "cuda":
        directory = snapshot_download(GPU_MODEL_ID, cache_dir=cache, tqdm_class=ActivityProgress,
                                      allow_patterns=["*.json", "*.txt", "pytorch_model.bin"])
    else:
        directory = snapshot_download(MODEL_ID, cache_dir=cache, local_dir=destination,
                                      allow_patterns=CPU_MODEL_FILES, tqdm_class=ActivityProgress)
    print(f"Model directory: {directory}", flush=True)


def main():
    operation = sys.argv[1]
    if operation == "install":
        install_gpu_dependencies()
    elif operation == "download":
        download_model(sys.argv[2])
    elif operation == "classify":
        request = json.load(sys.stdin)
        subprocess.run([str(gpu_runtime_path() / "Scripts" / "python.exe"),
                        str(Path(__file__).with_name("classification.py"))],
                       input=json.dumps(request).encode(), check=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)


if __name__ == "__main__":
    main()
