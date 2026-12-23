"""Generate a small synthetic EPUB for Ryopages tests."""
import base64, sys, zipfile
from pathlib import Path
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII=")
def make(path):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", '''<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>''')
        z.writestr("OEBPS/content.opf", '''<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:identifier id="bookid">urn:uuid:ryopages-fixture</dc:identifier>
<dc:title>The Ryopages Fixture</dc:title><dc:creator>Balraj Test</dc:creator>
<dc:language>en</dc:language><meta name="cover" content="cover"/>
</metadata>
<manifest>
<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
<item id="cover" href="cover.png" media-type="image/png" properties="cover-image"/>
<item id="css" href="style.css" media-type="text/css"/>
<item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>
<item id="ch2" href="ch2.xhtml" media-type="application/xhtml+xml"/>
<item id="ch3" href="ch3.xhtml" media-type="application/xhtml+xml"/>
</manifest>
<spine><itemref idref="ch1"/><itemref idref="ch2"/><itemref idref="ch3"/></spine>
</package>''')
        z.writestr("OEBPS/nav.xhtml", '''<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>
<nav epub:type="toc"><ol>
<li><a href="ch1.xhtml">Chapter One</a></li>
<li><a href="ch2.xhtml">Chapter Two</a><ol><li><a href="ch2.xhtml#deep">The Deep Bit</a></li></ol></li>
<li><a href="ch3.xhtml">Chapter Three</a></li>
</ol></nav></body></html>''')
        z.writestr("OEBPS/style.css", "h1 { color: #006876; } p { line-height: 1.5; }")
        z.writestr("OEBPS/cover.png", PNG)
        z.writestr("OEBPS/ch1.xhtml", '''<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Chapter One</title><link rel="stylesheet" href="style.css"/></head>
<body><h1>Chapter One</h1><p>It began with a scanner and a question paper.</p>
<p><img src="cover.png" alt="cover"/></p><p><a href="ch2.xhtml">Continue to chapter two</a></p></body></html>''')
        z.writestr("OEBPS/ch2.xhtml", '''<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Chapter Two</title><link rel="stylesheet" href="style.css"/></head>
<body><h1>Chapter Two</h1><p>The highlight knew exactly where it lived.</p>
<h2 id="deep">The Deep Bit</h2><p>Deep in the strip, glyphs stayed whole.</p></body></html>''')
        z.writestr("OEBPS/ch3.xhtml", '''<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Chapter Three</title></head>
<body><h1>Chapter Three</h1><p>And the reader remembered the place.</p></body></html>''')
if __name__ == "__main__":
    make(Path(sys.argv[1] if len(sys.argv) > 1 else "fixture.epub"))
