"""Offline integration fixtures; the installer executable itself never uses Python."""
import argparse
import contextlib
import datetime
import fcntl
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import pty
import select
import shutil
import struct
import subprocess
import tarfile
import tempfile
import termios
import threading
import time

parser=argparse.ArgumentParser()
parser.add_argument('installer',type=Path)
args=parser.parse_args()
installer=args.installer.resolve()
target=subprocess.check_output([str(installer),'--platform'],text=True).strip()
assert target in ('x86_64-linux','aarch64-linux','riscv64-linux','x86_64-macos','aarch64-macos'), target
def run(*args,**kw):
    return subprocess.check_output(args,text=True,stderr=subprocess.DEVNULL,**kw).strip()
with tempfile.TemporaryDirectory(prefix='ocean-native-installer-test-') as directory:
    root=Path(directory).resolve();home=root/'home';home.mkdir();temp=root/'temp';temp.mkdir()
    repos={}
    for name in ['ocean','ocean-src']:
        repo=root/name;run('git','init','-b','main',str(repo));repos[name]=repo
        run('git','-C',str(repo),'config','user.name','Installer Fixture')
        run('git','-C',str(repo),'config','user.email','fixture@example.invalid')
        (repo/'sample.oc').write_text('package sample;\n')
        if name=='ocean-src':
            nested=repo/'net'/'nested files'
            nested.mkdir(parents=True)
            (nested/'[sample].oc').write_text('package nested;\n')
            (nested/'helper.py').write_text('# fixture\n')
            (repo/'README.md').write_text('# Fixture\n')
            (repo/'zz.oc ').write_text('Trailing space in the extension\n')
            (repo/'notes.oc').mkdir()
            (repo/'notes.oc'/'README').write_text('Fixture notes\n')
            (repo/'link.oc').symlink_to('sample.oc')
        run('git','-C',str(repo),'add','.')
        run('git','-C',str(repo),'commit','-m','Fixture')
        for tag in ['0.5.0','1.0.0','nightly-2026.11.15']:
            run('git','-C',str(repo),'tag','-a',tag,'-m',tag)
    compiler=repos['ocean'];commit=run('git','-C',str(compiler),'rev-parse','HEAD');date=run('git','-C',str(compiler),'show','-s','--format=%cs','HEAD')
    run('git','-C',str(compiler),'checkout','-b','stable')
    (compiler/'stable-only').write_text('x');run('git','-C',str(compiler),'add','.');run('git','-C',str(compiler),'commit','-m','Stable only')
    run('git','-C',str(compiler),'tag','-f','-a','1.0.0','-m','Stable tag')
    commit=run('git','-C',str(compiler),'rev-parse','HEAD')
    date=run('git','-C',str(compiler),'show','-s','--format=%cs','HEAD')
    run('git','-C',str(compiler),'checkout','main')
    # Nightlies come directly from main; this fixture has no nightly branch.
    (compiler/'nightly-snapshot').write_text('x');run('git','-C',str(compiler),'add','.');run('git','-C',str(compiler),'commit','-m','Nightly only')
    run('git','-C',str(compiler),'tag','-f','-a','nightly-2026.11.15','-m','Nightly tag')
    run('git','-C',str(compiler),'checkout','main')
    (compiler/'main-only').write_text('x');run('git','-C',str(compiler),'add','.');run('git','-C',str(compiler),'commit','-m','Main only');run('git','-C',str(compiler),'tag','9.0.0')
    binary=root/'fixture-compiler'
    # A real native fixture, so there is no Python/shell fallback in the installed compiler.
    code=root/'fixture.c';code.write_text('#include <stdio.h>\nint main(void){puts("   __    __    _____ _____ _____ _____ _  _ \\n\\nOcean compiler (ocean) 1.0.0\\nCommit '+commit+' ('+date+'), built 2026-11-13T12:00:00Z\\nCopyright Connor Egan '+date[:4]+'");}\n')
    subprocess.run(['clang',str(code),'-o',str(binary)],check=True)
    nightlyCommit=run('git','-C',str(compiler),'rev-parse','nightly-2026.11.15^{commit}')
    nightlyCode=root/'nightly.c';nightlyCode.write_text(code.read_text().replace('1.0.0','nightly-2026.11.15').replace(commit,nightlyCommit))
    nightlyBinary=root/'fixture-nightly';subprocess.run(['clang',str(nightlyCode),'-o',str(nightlyBinary)],check=True)
    def archive(name='ocean', binary=binary):
        stream=io.BytesIO()
        with tarfile.open(fileobj=stream,mode='w',format=tarfile.PAX_FORMAT) as tar:
            tar.add(binary,arcname=name)
        return stream.getvalue()
    clang=root/'fixture-clang';clangSource=root/'clang.c';clangSource.write_text('#include <stdio.h>\nint main(void){puts("clang version fixture");}\n')
    subprocess.run(['clang',str(clangSource),'-o',str(clang)],check=True)
    bundle=io.BytesIO()
    with tarfile.open(fileobj=bundle,mode='w:xz') as tar:tar.add(clang,arcname='bin/clang')
    state={'body':archive(),'deps':bundle.getvalue(),'fail':False,'redirects':0,'chunked_deps':False}
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version='HTTP/1.1'
        def log_message(self,*args):pass
        def do_GET(self):
            if self.path.startswith('/api/repos/ocean-foundation/ocean/releases?'):
                releases=[]
                for tag,pre in [('nightly-2026.11.15',True),('1.0.0',False)]:
                    releases.append(dict(tag_name=tag,prerelease=pre,draft=False,assets=[dict(name=f'ocean_{tag}_{target}.tar',browser_download_url=f'http://127.0.0.1:{self.server.server_port}/redirect',digest='sha256:'+hashlib.sha256(state['body']).hexdigest()),dict(name=f'ocean-deps_{tag}_{target}.tar.xz',browser_download_url=f'http://127.0.0.1:{self.server.server_port}/deps.tar.xz',digest='sha256:'+hashlib.sha256(state['deps']).hexdigest())]))
                data=json.dumps(releases).encode();self.send_response(200)
            elif self.path=='/redirect':
                state['redirects']+=1;self.send_response(302);self.send_header('Location','/compiler.tar');self.send_header('Content-Length','0');self.send_header('Connection','close');self.end_headers();return
            elif self.path=='/deps.tar.xz':
                data=state['deps'];self.send_response(200)
                if state['chunked_deps']:
                    self.send_header('Transfer-Encoding','chunked');self.send_header('Connection','close');self.end_headers()
                    for i in range(0,len(data),4096):
                        part=data[i:i+4096]
                        self.wfile.write(f'{len(part):x}\r\n'.encode()+part+b'\r\n')
                    self.wfile.write(b'0\r\n\r\n');return
            elif self.path=='/compiler.tar':
                data=state['body'];self.send_response(503 if state['fail'] else 200)
            else:data=b'not found';self.send_response(404)
            self.send_header('Content-Length',str(len(data)));self.send_header('Connection','close');self.end_headers();self.wfile.write(data)
    with http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler) as server:
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        env=dict(os.environ,HOME=str(home),TMPDIR=str(temp),GITHUB_TOKEN='',OCEAN_INSTALLER_API_BASE=f'http://127.0.0.1:{server.server_port}/api',GIT_CONFIG_COUNT='2')
        for i,name in enumerate(['ocean','ocean-src']):
            env[f'GIT_CONFIG_KEY_{i}']=f'url.{repos[name]}.insteadOf';env[f'GIT_CONFIG_VALUE_{i}']=f'https://github.com/ocean-foundation/{name}.git'
        destination=home/'.local/lib/ocean'
        def invoke(input,success=False):
            result=subprocess.run([str(installer)],input=input,text=True,capture_output=True,env=env,timeout=120)
            assert (result.returncode==0)==success,(result.returncode,result.stdout,result.stderr)
            assert list(temp.iterdir())==[],list(temp.iterdir())
            return result
        result=invoke('2\ny\n1\nlatest\n',True)
        assert '[new tag]' not in result.stderr and 'origin/stable' not in result.stderr and 'origin/main' not in result.stderr,result.stderr
        assert '9.0.0' not in result.stdout,result.stdout
        assert 'nightly-2026.11.15' in result.stdout,result.stdout
        assert result.stdout.count('. 1.0.0')==1,result.stdout
        assert result.stdout.count('. 0.5.0')==1,result.stdout
        assert 'nightly tags from main' in result.stdout,result.stdout
        assert state['redirects']>0
        metadata=json.loads((destination/'installation.json').read_text())
        assert metadata['version']=='1.0.0' and metadata['commit']==commit,metadata
        assert metadata['build_date']=='2026-11-13T12:00:00Z',metadata
        source=destination/'src'
        assert {path.relative_to(source).as_posix() for path in source.rglob('*')}=={
            'sample.oc','net','net/nested files','net/nested files/[sample].oc',
        }
        assert (source/'sample.oc').read_text()=='package sample;\n'
        assert (source/'net/nested files/[sample].oc').read_text()=='package nested;\n'
        assert 'Ocean compiler' in run(str(destination/'bin/ocean'),'--version')
        profiles={p:p.read_bytes() for p in home.glob('.*') if p.is_file()}
        result=invoke('2\n\n');assert '1.0.0' in result.stdout and 'install_date' in result.stdout
        assert profiles=={p:p.read_bytes() for p in profiles}
        before=(destination/'installation.json').read_bytes()
        prefix=f'2\nremove {destination}\ny\n1\nlatest\n'
        state['fail']=True;invoke(prefix);assert before==(destination/'installation.json').read_bytes()
        state['fail']=False;state['body']=archive('../escape');invoke(prefix)
        assert before==(destination/'installation.json').read_bytes() and not (root/'escape').exists()
        state['body']=archive();invoke(prefix,True)
        assert profiles=={p:p.read_bytes() for p in profiles},'PATH block duplicated'
        state['chunked_deps']=True
        invoke(f'2\nremove {destination}\ny\n3\nlatest\n',True)
        state['chunked_deps']=False
        assert (destination/'bin/clang').is_file()
        assert json.loads((destination/'installation.json').read_text())['dependencies']=='bundle'
        # Declining a system package operation never invokes a real package manager.
        invoke(f'2\nremove {destination}\ny\n2\nn\n')
        state['body']=archive(binary=nightlyBinary)
        invoke(f'2\nremove {destination}\ny\n1\nlatest-nightly\n',True)
        metadata=json.loads((destination/'installation.json').read_text())
        assert metadata['version']=='nightly-2026.11.15' and metadata['commit']==nightlyCommit,metadata
        (destination/'installation.json').write_text('{')
        result=invoke('2\n\n');assert 'Unknown version' in result.stdout
        invoke('')
        # Exercise the serialized plan consumed after elevation without sudo,
        # host profile writes, or real package installation. Global plans omit
        # the per-user owner field, which must not abort apply after apt runs.
        tools=root/'fake-tools';tools.mkdir();packageLog=root/'package.log'
        fakeApt=tools/'apt-get'
        fakeApt.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$OCEAN_TEST_PACKAGE_LOG"\n')
        fakeApt.chmod(0o755)
        globalDestination=root/'global-ocean';globalProfile=root/'global-profile'
        globalPayload=root/'global-payload';(globalPayload/'bin').mkdir(parents=True)
        shutil.copy2(binary,globalPayload/'bin/ocean')
        plan=dict(system=True,destination=str(globalDestination),payload=str(globalPayload),
                  bin=str(globalDestination/'bin'),replace=False,dependencies='system',manager='apt-get',
                  entries=[dict(path=str(globalProfile),content='# Ocean fixture\n',whole=False)])
        request=root/'apply.json';request.write_text(json.dumps(plan))
        applyEnv=dict(env,PATH=str(tools)+os.pathsep+env.get('PATH',''),OCEAN_TEST_PACKAGE_LOG=str(packageLog))
        result=subprocess.run([str(installer),'--apply',str(request)],text=True,capture_output=True,env=applyEnv,timeout=30)
        assert result.returncode==0,(result.returncode,result.stdout,result.stderr)
        assert packageLog.read_text().splitlines()==['update','install -y clang lld build-essential libffi-dev libcurl4-openssl-dev pkg-config']
        assert (globalDestination/'bin/ocean').read_bytes()==binary.read_bytes()
        assert globalProfile.read_text()=='# Ocean fixture\n'
        assert not list(root.glob('global-ocean.install-*'))
        # Exercise the interactive TUI over a real POSIX PTY.
        tuiHome=root/'tui-home';tuiHome.mkdir()
        tuiEnv=dict(env,HOME=str(tuiHome))
        tuiDest=tuiHome/'.local/lib/ocean'
        state['body']=archive()
        master,slave=pty.openpty()
        fcntl.ioctl(slave,termios.TIOCSWINSZ,struct.pack('HHHH',24,90,0,0))
        proc=subprocess.Popen([str(installer)],stdin=slave,stdout=slave,stderr=subprocess.PIPE,env=tuiEnv)
        os.close(slave)
        buf=[b'']
        captured=[b'']
        def wait_for(needle):
            deadline=time.monotonic()+20
            while needle not in buf[0]:
                assert time.monotonic()<deadline,(needle,buf[0],proc.poll())
                if select.select([master],[],[],0.1)[0]:
                    try:
                        chunk=os.read(master,65536)
                        buf[0]+=chunk
                        captured[0]+=chunk
                    except OSError:break
            buf[0]=b''
        try:
            wait_for(b'Choose where to install Ocean:')
            os.write(master,b'\x1b[B\r')  # Down -> Current user, Enter
            wait_for(b'Choose how to handle dependencies:')
            os.write(master,b'\r')  # Skip, Enter
            wait_for(b'Continue with these installation')
            os.write(master,b'\r')  # Continue & fetch releases
            wait_for(b'Search:')
            os.write(master,b'1.0\r')  # fuzzy filter to 1.0.0, Enter
            wait_for(b'installed in')
            assert proc.wait(timeout=30)==0,proc.stderr.read()
        finally:
            if proc.poll() is None:proc.kill();proc.wait()
            os.close(master)
        assert b'\x1b[?1049h' not in captured[0],'inline TUI must not enter alt screen'
        assert b'Downloading compiler' in captured[0] and b'100%' in captured[0] and '█'.encode() in captured[0], captured[0]
        assert list(temp.iterdir())==[],list(temp.iterdir())
        tuiMeta=json.loads((tuiDest/'installation.json').read_text())
        assert tuiMeta['version']=='1.0.0' and tuiMeta['commit']==commit,tuiMeta
        assert (tuiDest/'bin/ocean').is_file()
        # Verify --no-tui forces plain-text prompts even on a PTY.
        master,slave=pty.openpty()
        fcntl.ioctl(slave,termios.TIOCSWINSZ,struct.pack('HHHH',24,90,0,0))
        proc=subprocess.Popen([str(installer),'--no-tui'],stdin=slave,stdout=slave,stderr=subprocess.PIPE,env=tuiEnv)
        os.close(slave)
        buf[0]=b''
        try:
            wait_for(b'Installation scope [1]:')
            os.write(master,b'\x04')
            assert proc.wait(timeout=10)!=0
        finally:
            if proc.poll() is None:proc.kill();proc.wait()
            os.close(master)
        server.shutdown();thread.join()
print('Native installer integration fixtures passed.')
