"""从仓库根启动独立网页服务。"""
from pathlib import Path
import runpy
import sys

deploy = Path(__file__).resolve().parent / 'deploy'
sys.path.insert(0, str(deploy))
runpy.run_path(str(deploy / 'coda.py'), run_name='__main__')
