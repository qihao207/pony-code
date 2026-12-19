"""Real Linux PTY test: Chinese/emoji erase under initially disabled IUTF8."""
import json
import os
import pty
import select
import subprocess
import sys
import termios
import time


def run_case(prefix, erases, suffix, expected):
    master,slave=pty.openpty()
    attributes=termios.tcgetattr(slave)
    flag=getattr(termios,"IUTF8",0x4000)
    attributes[0]&=~flag
    attributes[3]|=termios.ICANON
    termios.tcsetattr(slave,termios.TCSANOW,attributes)
    erase=attributes[6][termios.VERASE]
    if isinstance(erase,int):erase=bytes([erase])
    code=r"""
import json,sys
from src.agent.loop import Engine
from src import terminal
if sys.argv[1] == 'baseline':
    from contextlib import nullcontext
    from src.utils import terminal_input
    terminal_input.utf8_terminal_input = nullcontext
try:
    value=terminal.readline('ASK > ')
    print('\nRESULT='+json.dumps({'input':value},ensure_ascii=True),flush=True)
except Exception as e:
    print('\nRESULT='+json.dumps({'error':type(e).__name__},ensure_ascii=True),flush=True)
"""
    proc=subprocess.Popen([sys.executable,'-u','-c',code,'baseline' if '--baseline' in sys.argv else 'fixed'],stdin=slave,stdout=slave,stderr=slave)
    os.close(slave)
    output=b''
    try:
        deadline=time.monotonic()+15
        sent=False
        while time.monotonic()<deadline:
            if select.select([master],[],[],.1)[0]:
                try:chunk=os.read(master,65536)
                except OSError:break
                if not chunk:break
                output+=chunk
            if b'ASK > ' in output and not sent:
                os.write(master,prefix.encode('utf-8')+erase*erases+suffix.encode('utf-8')+b'\n')
                sent=True
            if b'RESULT=' in output and b'\n' in output.split(b'RESULT=',1)[1]:break
        proc.wait(timeout=3)
        if b'RESULT=' not in output:
            raise RuntimeError('PTY child did not return a result: '+repr(output))
        result=json.JSONDecoder().raw_decode(output.split(b'RESULT=',1)[1].splitlines()[0].decode('ascii'))[0]
        return {'prefix':prefix,'erase_count':erases,'suffix':suffix,'expected':expected,
                'actual':result,'passed':result.get('input')==expected}
    finally:
        if proc.poll() is None:
            proc.kill();proc.wait()
        os.close(master)


def main():
    cases=[('你的知识错',1,'时','你的知识时'),
           ('你的知识',2,'新知识','你的新知识'),
           ('不要修改代码错',1,'','不要修改代码'),
           ('hello错',1,'world','helloworld'),
           ('中文😀',1,'好','中文好')]
    results=[run_case(*case) for case in cases]
    print(json.dumps(results,ensure_ascii=False,indent=2))
    if '--baseline' in sys.argv:
        return 0 if all(r['actual'].get('error')=='InvalidUserInput' for r in results) else 1
    return 0 if all(r['passed'] for r in results) else 1


if __name__=='__main__':raise SystemExit(main())
