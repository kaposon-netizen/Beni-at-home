"""Clone installed Ollama model files into Beni's independent local runtime.

Uses macOS copy-on-write when available, never modifies the source model store.
No model download, cloud inference, robot traffic, or global Ollama settings.
"""
import json
from pathlib import Path
import subprocess

ROOT=Path(__file__).resolve().parent
source=Path.home()/'.ollama/models'
destination=ROOT/'data/ollama-models'
if not source.is_dir():
    raise SystemExit('没有找到已安装的本地模型权重')
if not destination.exists():
    destination.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    subprocess.run(['/bin/cp','-cR',str(source),str(destination)],check=True)
    destination.chmod(0o700)
print(json.dumps({'model_files_ready':destination.is_dir(),'independent_port':11436,
                  'source_modified':False,'robot_connected':False}))
