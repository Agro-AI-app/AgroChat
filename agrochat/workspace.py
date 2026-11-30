import re
from pathlib import PurePosixPath

from open_webui.models.chats import Chats
from open_webui.models.files import Files
from open_webui.models.users import Users
from open_webui.utils.access_control.files import has_access_to_file
from open_webui.utils.chat_id import is_saved_chat_id


INLINE_IMAGE = re.compile(r'data:image/(png|jpeg|gif|webp|bmp|tiff);base64,', re.ASCII)
FILE_ID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', re.IGNORECASE | re.ASCII)
WORKSPACE_PROMPT = """

##### Python workspace

- Python runs in Pyodide in the browser. Use `os.listdir('/attachments')` to find chat and project input files.
- Read input file bytes from `/attachments/`; these inputs are mounted fresh for each execution.
- For image conversion, use `from PIL import Image`. Pillow is loaded automatically when imported.
- TIFF attachments are binary files. Use Python to open them instead of relying on an image preview.
- Save requested output files under `/mnt/uploads/` and tell the user the filename and that it is available in the file browser.
- Do not install packages or use `subprocess`.
"""


async def interpreter_files(metadata, request_files, load_branch):
    user = await Users.get_user_by_id(metadata.get('user_id'))
    if not user:
        return []
    chat_id, message_id = metadata.get('chat_id'), metadata.get('user_message_id')
    branch = None
    if is_saved_chat_id(chat_id) and message_id and await Chats.get_chat_by_id_and_user_id(chat_id, user.id):
        branch = await load_branch(chat_id, message_id)
    messages = branch or [metadata.get('user_message') or {}]
    # Latest attachments keep their original name when several uploads share it.
    entries = [entry for message in reversed(messages) for entry in (message.get('files') or [])]
    entries.extend(request_files or [])
    entries.extend(metadata.get('folder_knowledge') or [])

    mounted, seen, names = [], set(), set()
    for entry in entries:
        if not isinstance(entry, dict) or entry.get('type') not in {'file', 'doc', 'image'}:
            continue
        file_id = entry.get('id')
        url = entry.get('url')
        inline = INLINE_IMAGE.match(url) if entry['type'] == 'image' and isinstance(url, str) else None
        if isinstance(file_id, str) and FILE_ID.fullmatch(file_id):
            if file_id in seen:
                continue
            seen.add(file_id)
            file = await Files.get_file_by_id(file_id)
            if not file or not file.path or (file.user_id != user.id and not await has_access_to_file(file_id, 'read', user)):
                continue
            source, name = {'id': file.id}, file.filename
        elif inline and url not in seen:
            seen.add(url)
            source, name = {'inline': url[inline.end():]}, entry.get('name') or f'image.{inline[1]}'
        else:
            continue
        name = re.sub(r'[\x00-\x1f\x7f/\\]', '_', str(name)).strip(' .') or 'file'
        path = PurePosixPath(name)
        number = 2
        while name in names:
            name = f'{path.stem}-{number}{path.suffix}'
            number += 1
        names.add(name)
        mounted.append({**source, 'name': name})
    return mounted


def with_workspace(native_event_call, load_branch):
    async def get_event_call(metadata):
        call = await native_event_call(metadata)
        if call is None:
            return None

        async def workspace_call(event):
            if event.get('type') == 'execute:python':
                data = event['data']
                files = await interpreter_files(metadata, data.get('files'), load_branch)
                event = {**event, 'data': {**data, 'files': files}}
            return await call(event)

        return workspace_call

    return get_event_call


def patched_assets(frontend):
    """Keep the pinned interpreter's fetch and output UI, with transient input mounts in both runtimes."""
    assets = {}
    for folder, pattern, replacements in (
        ('chunks', 'BnHP*.js', (
            ('{type:"image",url:$s}', '{type:"image",name:Wr.name,url:$s}'),
            # Preserve TIFF bytes and send a file reference, not an unsupported vision image.
            ('if(ur=await Fk(ur),Xc(ur.type)||$_(ur)){',
             'if(/\\.tiff?$/i.test(ur.name)||/^image\\/(?:x-)?tiff?$/i.test(ur.type)){'
             'if(d())return Mt.error(c().t("TIFF uploads require a regular chat."));'
             'return ps(new File([ur],ur.name,{type:"application/octet-stream"}),!1)}'
             'if(ur=await Fk(ur),Xc(ur.type)||$_(ur)){'),
        )),
        ('chunks', '*.js', (
            ('if (files && files.length > 0) upload(files);\n\t\ttry {',
             'const inputs = "/attachments", fs = pyodide.FS;\n'
             '\t\tfs.mkdirTree(inputs); fs.mount(fs.filesystems.MEMFS, {}, inputs);\n'
             '\t\ttry {\n\t\t\tupload(files || [], inputs);'),
            ('\n\t\t}\n\t\tpost({ id: id, result: result, stdout: stdout, stderr: stderr });',
             '\n\t\t} finally { fs.unmount(inputs); fs.rmdir(inputs); }'
             '\n\t\tpost({ id: id, result: result, stdout: stdout, stderr: stderr });'),
            ("window.addEventListener('message', async function (event) {\n\t\tif (event.source !== parent) return;",
             "let jobs = Promise.resolve();\n"
             "\twindow.addEventListener('message', event => {\n"
             "\t\tif (event.source === parent) jobs = jobs.then(() => onMessage(event));\n"
             "\t});\n\tasync function onMessage(event) {"),
            ('\n\t});\n})();\n`,hl=', '\n\t}\n})();\n`,hl='),
        )),
        ('nodes', '0.*.js', (
            ('_e=[/\\bimport\\s+requests', '_e=[/\\b(?:from|import)\\s+PIL\\b/.test(c)?"pillow":null,/\\bimport\\s+requests'),
            ('if(g){const oe=await $a(g);oe&&Re.push({name:W,data:oe})}',
             'const oe=se?.inline?Uint8Array.from(atob(se.inline),x=>x.charCodeAt(0)):g?await $a(g):null;'
             'if(oe)Re.push({name:W,data:oe})'),
        )),
        ('workers', 'pyodide.worker-*.js', (
            (',r&&r.length>0&&(Fe(r),A());try{',
             ';const inputs="/attachments",fs=self.pyodide.FS;je(inputs);fs.mount(fs.filesystems.MEMFS,{},inputs);'
             'try{Fe(r||[],inputs);'),
            ('String(i)}self.postMessage({id:e,result:self.result,stdout:self.stdout,stderr:self.stderr})',
             'String(i)}finally{fs.unmount(inputs);fs.rmdir(inputs)}'
             'self.postMessage({id:e,result:self.result,stdout:self.stdout,stderr:self.stderr})'),
            ('self.onmessage=async e=>',
             'let jobs=Promise.resolve();self.onmessage=e=>{jobs=jobs.then(()=>onMessage(e)).catch(error=>'
             'self.postMessage({id:e.data.id,stderr:String(error)}))};const onMessage=async e=>'),
        )),
    ):
        matches = []
        for path in (frontend / '_app' / 'immutable' / folder).glob(pattern):
            source = path.read_text(encoding='utf-8')
            if all(source.count(old) == 1 for old, _ in replacements):
                for old, new in replacements:
                    source = source.replace(old, new, 1)
                matches.append((path.relative_to(frontend).as_posix(), source))
        if len(matches) != 1:
            raise RuntimeError(f'Unexpected Open WebUI workspace bundle: {folder}/{pattern}')
        assets.update(matches)
    return assets
