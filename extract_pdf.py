import io,sys
try:  # resource limits are Unix-only; Windows still has the parent's 60s timeout.
    import resource
    resource.setrlimit(resource.RLIMIT_AS,(512*1024*1024,512*1024*1024))
    resource.setrlimit(resource.RLIMIT_CPU,(50,50))
except ImportError:
    pass
from pypdf import PdfReader
raw=sys.stdin.buffer.read(10*1024*1024+1)
if len(raw)>10*1024*1024:raise ValueError('Too large')
r=PdfReader(io.BytesIO(raw))
if r.is_encrypted or not 1<=len(r.pages)<=60:raise ValueError('Invalid pages/encryption')
# Pictures (a school logo, a diagram) are allowed. They are not shown to students, so tell the
# teacher to check any question that depends on a diagram.
def has_image(page):
    resources=page.get('/Resources')
    if not resources:return False
    resources=resources.get_object()
    if '/XObject' not in resources:return False
    return any(obj.get_object().get('/Subtype')=='/Image' for obj in resources['/XObject'].get_object().values())
if any(has_image(page) for page in r.pages):sys.stderr.write('HAS_IMAGES\n')
# Pages are separated by form feeds so the parser can drop page numbers at page edges.
text='\f'.join(page.extract_text() or '' for page in r.pages)
if not 25<=len(text)<=600000:raise ValueError('Invalid text length')
sys.stdout.buffer.write(text.encode('utf-8'))  # bytes, so Windows does not turn \n into \r\n
