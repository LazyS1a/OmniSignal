import hashlib
import io

from PIL import Image, ImageOps
import pytest

from omnisignal.knowledge.image_derivatives import thumbnail_jpeg
from omnisignal.knowledge.image_derivatives import ENV
from omnisignal.workbench.analysis import AnalysisService
from omnisignal.workbench.store import Store, Conflict


def source(mode='RGB', orientation=1, size=(160, 96)):
    with Image.new('RGB', size) as rgb:
        rgb.putdata([((x*7)%256, (y*11)%256, (x+y)%256)
                     for y in range(size[1]) for x in range(size[0])])
        with rgb.convert(mode) as im:
            exif = Image.Exif(); exif[274] = orientation
            with io.BytesIO() as out:
                im.save(out, 'JPEG' if mode == 'CMYK' else 'PNG', exif=exif)
                return out.getvalue()


def legacy(data, size, quality):
    with Image.open(io.BytesIO(data)) as original:
        with ImageOps.exif_transpose(original) as oriented:
            with oriented.convert('RGB') as thumb:
                thumb.thumbnail(size)
                with io.BytesIO() as out:
                    thumb.save(out, 'JPEG', quality=quality)
                    return out.getvalue()


@pytest.mark.parametrize('mode', ['RGB', 'RGBA', 'L', 'P', 'CMYK'])
@pytest.mark.parametrize('orientation', range(1, 9))
@pytest.mark.parametrize('lowcopy', [False, True])
def test_exact_jpeg_parity_orientation_modes_and_original_unchanged(mode, orientation, lowcopy, monkeypatch):
    monkeypatch.setenv(ENV, str(lowcopy).lower())
    data = source(mode, orientation)
    old_sha = hashlib.sha256(data).hexdigest()
    expected = legacy(data, (100, 80), 85)
    opened = Image.open(io.BytesIO(data))
    actual = thumbnail_jpeg(opened, (100, 80), quality=85)
    assert actual == expected
    assert hashlib.sha256(data).hexdigest() == old_sha
    with pytest.raises(ValueError):
        opened.getpixel((0, 0))
    with Image.open(io.BytesIO(actual)) as out:
        assert out.mode == 'RGB' and out.width <= 100 and out.height <= 80


def test_rgb_removes_two_full_size_copies(monkeypatch):
    monkeypatch.setenv(ENV, 'true')
    data = source()
    original_copy = Image.Image.copy
    copies = []
    def copied(im):
        if im.size == (160, 96):
            copies.append(im.mode)
        return original_copy(im)
    monkeypatch.setattr(Image.Image, 'copy', copied)
    expected = legacy(data, (200, 200), 82)
    assert len(copies) >= 2
    copies.clear()
    assert thumbnail_jpeg(Image.open(io.BytesIO(data)), (200, 200), quality=82) == expected
    assert copies == []


def test_default_retains_legacy_full_size_operations(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)
    data = source()
    original_copy = Image.Image.copy
    copies = []
    def copied(im):
        if im.size == (160, 96):
            copies.append(im.mode)
        return original_copy(im)
    monkeypatch.setattr(Image.Image, 'copy', copied)
    thumbnail_jpeg(Image.open(io.BytesIO(data)), (200, 200), quality=82)
    assert len(copies) >= 2


@pytest.mark.parametrize('lowcopy', [False, True])
def test_closes_source_and_derived_on_encoder_failure(monkeypatch, lowcopy):
    monkeypatch.setenv(ENV, str(lowcopy).lower())
    opened = Image.open(io.BytesIO(source('RGBA')))
    derived = []
    original_convert = Image.Image.convert
    def convert(im, *args, **kwargs):
        result = original_convert(im, *args, **kwargs)
        derived.append(result)
        return result
    def broken(*args, **kwargs):
        raise OSError('fixture encoder failure')
    monkeypatch.setattr(Image.Image, 'convert', convert)
    monkeypatch.setattr(Image.Image, 'save', broken)
    with pytest.raises(OSError):
        thumbnail_jpeg(opened, (100, 80), quality=85)
    for im in [opened, *derived]:
        with pytest.raises(ValueError):
            im.getpixel((0, 0))


def test_store_and_analysis_derivatives_preserve_source_metadata(tmp_path):
    data = source('RGB', 6, (1600, 1200))
    store = Store(tmp_path/'store')
    asset = store.import_asset({'title':'Synthetic', 'source_url':'https://example.invalid/derivative'}, data)
    assert asset['width'] == 1600 and asset['height'] == 1200
    assert asset['sha256'] == hashlib.sha256(data).hexdigest()
    assert (store.images/asset['image_file']).read_bytes() == data
    assert (store.images/asset['thumbnail_file']).read_bytes() == legacy(data, (640, 640), 82)
    service = AnalysisService(store)
    assert service._image(asset) == legacy(data, (1024, 1024), 85)
    assert (store.images/asset['image_file']).read_bytes() == data


def test_malformed_source_rejected_by_store_without_asset(tmp_path):
    store = Store(tmp_path/'store')
    with pytest.raises(Conflict):
        store.import_asset({'title':'Synthetic', 'source_url':'https://example.invalid/broken'}, b'not an image')
    with store.db() as db:
        assert db.execute('select count(*) from assets').fetchone()[0] == 0


def test_truncated_decode_closes_opened_source():
    data = source('RGB', 1, (320, 192))
    opened = Image.open(io.BytesIO(data[:100]))
    with pytest.raises(OSError):
        thumbnail_jpeg(opened, (100, 80), quality=85)
    with pytest.raises(ValueError):
        opened.getpixel((0, 0))
