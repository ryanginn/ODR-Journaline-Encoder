# radiovis2odr

Takes a station's **RadioVIS** feed (ETSI TS 101 499) and writes it into the files **ODR-PadEnc** reads, so its slides and text go out on your DAB multiplex as MOT slideshow (SLS) and DLS:

| RadioVIS message | Written to | ODR-PadEnc option |
|---|---|---|
| `SHOW <image url>` on `…/image` | the slide, e.g. `/root/dab/mot/P01/slide/slide.jpg` | `-d /root/dab/mot/P01/slide` |
| `TEXT <text>` on `…/text` | the DLS file, e.g. `/root/dab/mot/P01/INFO.dls` | `-t /root/dab/mot/P01/INFO.dls` |

You give it the service's bearer details and it finds everything else on RadioDNS (ETSI TS 103 270), the same way the [radiodns.org checker](https://radiodns.org/nwp/tools/) does:
`0.c221.ce15.ce1.dab.radiodns.org` → CNAME `radiodns.api.bbci.co.uk` → SRV `_radiovis._tcp` → `stomp.radiovis….bbci.co.uk:61613`, topic `/topic/dab/ce1/ce15/c221/0/{image,text}`.

Python 3 standard library only. With **Pillow** installed (`apt install python3-pil`), slides are converted to JPEG, scaled to fit 320×240 and kept under 50 kB; without it they're written exactly as downloaded (ODR-PadEnc built with ImageMagick will convert them itself).

## Set up

Edit the `SETTINGS` block at the top of `radiovis2odr.py`. One `SERVICES` entry per station; it ships with R na Gàidheal:

```python
SERVICES = [
    {
        "name": "R na Gaidheal",
        "bearer": "dab",
        "ecc": "ce1",          # GCC as RadioDNS uses it, or just the ECC "e1"
        "eid": "CE15",
        "sid": "C221",
        "scids": "0",
        "slide": "/root/dab/mot/P01/slide/slide.jpg",
        "dls": "/root/dab/mot/P01/INFO.dls",
    },
]
```

FM stations work too: `"bearer": "fm", "ecc": "e1", "pi": "C201", "freq": 97.4`. To skip the RadioDNS lookup, add `"stomp_host"` / `"stomp_port"`.

Check the lookup first:

```bash
./radiovis2odr.py --lookup-only
```

Then run it (or install the systemd unit, `radiovis2odr.service`):

```bash
./radiovis2odr.py
```

A single service can also be given entirely on the command line:

```bash
./radiovis2odr.py --bearer dab --ecc ce1 --eid CE15 --sid C221 --scids 0 --slide /root/dab/mot/P01/slide/slide.jpg --dls /root/dab/mot/P01/INFO.dls
```

## Behaviour

- Files are written to a dot-file in the same folder and renamed into place, so ODR-PadEnc never reads half a slide (it ignores dot-files when scanning the slide folder).
- Only changes are written. DLS text is whitespace-tidied and cut to 128 characters at a word boundary; `DLS_STRIP_PREFIXES` can drop a fixed lead-in such as `Now playing: `.
- `trigger-time` is honoured: `NOW` is applied at once, a future timestamp is applied at that time.
- STOMP heart-beats are negotiated and sent; if the connection drops or goes silent for `STOMP_IDLE_TIMEOUT`, it looks the service up again and reconnects with back-off (5 s up to 5 min).
- If your resolver won't answer CNAME/SRV queries, the lookups fall back to DNS-over-HTTPS (`DNS_OVER_HTTPS`, set it to `""` to turn that off).
- `-v` logs every STOMP frame.
