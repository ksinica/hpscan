# hpscan

Scan from an HP Photosmart B110 to a PNG file over USB. No HP driver needed.

HP stopped making macOS drivers for this printer, but the scanner still works
fine. This tool talks to it directly.

## What you need

- An HP Photosmart B110, turned on and plugged in with a USB cable
- macOS (Linux should work too, but it is not tested)
- Python 3
- libusb

## Install

```sh
brew install libusb
cd hpscan
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
source .venv/bin/activate
```

The last line turns on the Python environment. Run it again in every new
terminal window before you use `hpscan.py`.

Check that it can see the scanner:

```sh
./hpscan.py --info
```

You should see something like this:

```
Photosmart B110 series
  platen: 215.9 x 296.9 mm
  resolution: 75-1200 dpi
```

## Use

Put the document on the glass and run:

```sh
./hpscan.py
```

This scans the whole glass in colour at 300 dpi. The file is saved in the
current folder with a name like `scan-20261228-173700.png`. A full page takes
about 20 seconds.

More examples:

```sh
./hpscan.py page.png                  # choose the file name
./hpscan.py page.png --gray           # greyscale
./hpscan.py page.png --crop           # cut out the document and straighten it
./hpscan.py page.png --dpi 600        # higher resolution
./hpscan.py page.png --size 210x297   # scan only this area, in mm
```

You can mix the options, for example `./hpscan.py id.png --gray --crop`.

## Options

| Option | What it does |
| --- | --- |
| `output` | Name of the PNG file. If you leave it out, a name with the date and time is used. |
| `--dpi N` | Resolution. Default is 300. The scanner accepts 75 to 1200. |
| `--gray` | Scan in greyscale instead of colour. |
| `--crop` | Find the document on the glass, cut away the empty area and straighten it. |
| `--size WxH` | Scan only an area of this size in mm, starting from the corner of the glass. |
| `--info` | Show the scanner limits and exit. Does not scan. |
| `--debug` | Print the raw USB packets. Useful when something goes wrong. |

## About `--crop`

The scanner lid is white. `--crop` looks for everything that is not white and
keeps that part.

This works well for cards, photos, receipts and coloured paper. It does not
work well for a white page with white margins: the tool cannot see where the
paper ends, so it crops to the text. For full pages, leave `--crop` off or use
`--size 210x297`.

If the document is rotated a little (up to about 20 degrees), `--crop` turns it
straight.

## Problems

**"No HP device with a DOT4 interface found"**
The printer is off or not plugged in. Check the cable and try again.

**"scanner is busy"**
Another program is using the scanner, or an earlier scan was stopped halfway.
Turn the printer off and on again.

**"libusb not found"**
Run `brew install libusb`.

**The scan hangs**
Press Ctrl+C, turn the printer off and on, and try again.

## How it works

The printer has a USB interface that carries several services at once
(IEEE 1284.4, also called DOT4). One of these services is `HP-SCAN`.

The tool opens that service and sends SCL commands, HP's old scanner control
language. For example `ESC*a300R` sets the resolution to 300 dpi and `ESC*f0S`
starts the scan.

The scanner sends the picture back as raw, uncompressed pixels. The tool saves
them as a PNG, so no quality is lost.

The protocol details come from the open source
[HPLIP](https://developers.hp.com/hp-linux-imaging-and-printing) project.

## Other HP printers

Only the Photosmart B110 is tested. Other HP all-in-one printers from the same
time that use SCL over DOT4 may also work. Newer HP printers use a different
protocol and will not work.

## Files

- `hpscan.py` — the program
- `requirements.txt` — Python packages
