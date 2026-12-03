import datetime
import gc
import glob
import os
import random
import string
import time
import uuid
from typing import Optional, Union

import settings
from PIL import Image as PILImage
from PIL import ImageOps
from storage import get_cache_storage, get_image_storage
from wand.exceptions import MissingDelegateError
from wand.image import Image

if settings.ALLOW_REMOVE_BG:
    try:
        from rembg import remove as rembg_remove
    except ImportError:
        raise ImportError("ALLOW_REMOVE_BG is enabled but rembg is not installed. Install with: pip install rembg[cpu]")
else:
    rembg_remove = None

if settings.ALLOW_UPSCALE:
    import onnxruntime as _ort

    _UPSCALE_MODEL_PATH = os.path.join(os.path.dirname(__file__), "..", "realesrgan_x4plus.onnx")
    if not os.path.isfile(_UPSCALE_MODEL_PATH):
        raise FileNotFoundError(f"ALLOW_UPSCALE is enabled but model not found at {_UPSCALE_MODEL_PATH}")
    _upscale_session = _ort.InferenceSession(_UPSCALE_MODEL_PATH)
else:
    _upscale_session = None

if settings.NUDE_FILTER_MAX_THRESHOLD:
    from nudenet import NudeClassifier

    nude_classifier = NudeClassifier()
else:
    nude_classifier = None


AUTOCROP_ALPHA_THRESHOLD = 10


class InvalidSizeError(Exception):
    pass


class CollisionError(Exception):
    pass


class PathTraversalError(Exception):
    pass


def get_size_from_string(size: str) -> Union[int, str]:
    try:
        size_int = int(size)
        if len(settings.VALID_SIZES) and size_int not in settings.VALID_SIZES:
            raise InvalidSizeError
        return size_int
    except ValueError:
        return ""


def clear_imagemagick_temp_files() -> None:
    """
    A bit of a hacky solution to prevent exhausting the cache ImageMagick uses on disk.
    It works by checking for imagemagick cache files under /tmp/
    and removes those that are older than settings.MAX_TMP_FILE_AGE in seconds.
    """
    imagemagick_temp_files = glob.glob("/tmp/magick-*")
    for filepath in imagemagick_temp_files:
        modified = datetime.datetime.strptime(
            time.ctime(os.path.getmtime(filepath)),
            "%a %b %d %H:%M:%S %Y",
        )
        diff = datetime.datetime.now() - modified
        seconds = diff.seconds
        if seconds > settings.MAX_TMP_FILE_AGE:
            os.remove(filepath)


def get_random_filename() -> str:
    random_string = generate_random_filename()
    if settings.NAME_STRATEGY == "randomstr":
        storage = get_image_storage()
        file_exists = len(storage.list_files(f"{random_string}.")) > 0
        if file_exists:
            return get_random_filename()
    return random_string


def generate_random_filename() -> str:
    if settings.NAME_STRATEGY == "uuidv4":
        return str(uuid.uuid4())
    elif settings.NAME_STRATEGY == "randomstr":
        return "".join(random.choices(string.ascii_lowercase + string.digits + string.ascii_uppercase, k=5))
    return ""


def resize_image(path: str, width: Union[int, str], height: Union[int, str], output_path: str) -> None:
    _, extension = os.path.splitext(path)

    is_animated_webp = False

    with Image(filename=path) as src:
        is_animated_webp = extension == ".webp" and len(src.sequence) > 1

        if is_animated_webp:
            img = src.convert("gif")
        else:
            img = src.clone()

    try:
        current_aspect_ratio = img.width / img.height

        # Convert to integers if they're strings or empty
        width_int = int(width) if width else 0
        height_int = int(height) if height else 0

        if not width_int:
            width_int = int(current_aspect_ratio * height_int)

        if not height_int:
            height_int = int(width_int / current_aspect_ratio)

        desired_aspect_ratio = width_int / height_int

        # Crop the image to fit the desired AR
        if desired_aspect_ratio > current_aspect_ratio:
            newheight = int(img.width / desired_aspect_ratio)
            img.crop(
                0,
                int((img.height / 2) - (newheight / 2)),
                width=img.width,
                height=newheight,
            )
        else:
            newwidth = int(img.height * desired_aspect_ratio)
            img.crop(
                int((img.width / 2) - (newwidth / 2)),
                0,
                width=newwidth,
                height=img.height,
            )

        img.sample(width_int, height_int)

        if is_animated_webp:
            with img.convert("webp") as converted:
                converted.strip()
                converted.save(filename=output_path)
        else:
            img.strip()
            img.save(filename=output_path)
    finally:
        img.close()
        gc.collect()


def check_nudity_filter(filepath: str) -> bool:
    """Check if image passes nudity filter"""
    if settings.NUDE_FILTER_MAX_THRESHOLD and nude_classifier is not None:
        unsafe_val = nude_classifier.classify(filepath).get(filepath, {}).get("unsafe", 0)
        return unsafe_val >= settings.NUDE_FILTER_MAX_THRESHOLD
    return False


def delete_image(filename: str) -> int:
    """Delete an image and all its cached resized versions.

    Returns the number of cached files deleted.
    Raises PathTraversalError if filename attempts directory traversal.
    """
    # Sanitize filename to prevent path traversal
    if "/" in filename or "\\" in filename or ".." in filename:
        raise PathTraversalError("Invalid filename")

    image_storage = get_image_storage()
    cache_storage = get_cache_storage()

    if not image_storage.file_exists(filename):
        raise FileNotFoundError(f"Image {filename} not found")

    image_storage.delete_file(filename)

    # Find and delete cached resized versions
    filename_without_ext, extension = os.path.splitext(filename)
    cached_files = [
        f
        for f in cache_storage.list_files(f"{filename_without_ext}_")
        if f.endswith(extension)
    ]

    for cached_file in cached_files:
        cache_storage.delete_file(cached_file)

    return len(cached_files)


def remove_background(filepath: str, autocrop: bool = False) -> None:
    """Remove background from image using rembg, optionally autocrop to content bounds."""
    assert rembg_remove is not None  # guaranteed by startup check
    with PILImage.open(filepath) as img:
        # PIL ignores EXIF orientation and the PNG we save drops it, so apply it now.
        oriented = ImageOps.exif_transpose(img)
        result = rembg_remove(oriented, force_return_bytes=False)
    if not isinstance(result, PILImage.Image):
        raise TypeError(f"rembg returned {type(result).__name__}, expected PIL Image")

    try:
        if autocrop:
            result = result.convert("RGBA")
            alpha = result.split()[3].point(lambda v: 0 if v <= AUTOCROP_ALPHA_THRESHOLD else 255)  # type: ignore[reportUnknownLambdaType]
            bbox = alpha.getbbox()
            if bbox:
                result = result.crop(bbox)

        result.save(filepath, format="PNG")
    finally:
        result.close()


def upscale_image(filepath: str) -> None:
    """Upscale image 4x using Real-ESRGAN ONNX model."""
    assert _upscale_session is not None  # guaranteed by startup check
    import numpy as np

    with PILImage.open(filepath) as img:
        pixel_count = img.width * img.height
        if pixel_count > settings.UPSCALE_MAX_PIXELS:
            raise ValueError(
                f"Image too large to upscale ({img.width}x{img.height} = {pixel_count} pixels, max {settings.UPSCALE_MAX_PIXELS})"
            )
        rgb = img.convert("RGB")

    img_np = np.array(rgb, dtype=np.float32) / 255.0
    rgb.close()
    img_tensor = img_np.transpose(2, 0, 1)[np.newaxis, ...]

    output = _upscale_session.run(None, {"input": img_tensor})[0]
    output_np = output.squeeze(0).transpose(1, 2, 0).clip(0, 1)
    result = PILImage.fromarray((output_np * 255).astype(np.uint8))

    try:
        result.save(filepath, format="PNG")
    finally:
        result.close()


def process_image(tmp_filepath: str, output_filename: str, output_type: str, is_svg: bool = False) -> Optional[str]:
    """Process and save image with appropriate format conversion"""
    error = None
    storage = get_image_storage()

    try:
        if storage.file_exists(output_filename):
            raise CollisionError
        if output_type == "mp4":
            if settings.ALLOW_VIDEO:
                storage.upload_from_path(tmp_filepath, output_filename)
            else:
                error = "Invalid Filetype"
        elif output_type == "svg":
            storage.upload_from_path(tmp_filepath, output_filename)
        else:
            # Process to a temp file, then upload
            tmp_output = tmp_filepath + f".out.{output_type}"
            try:
                with Image(filename=tmp_filepath) as img:
                    # Rotate pixels to match the EXIF Orientation tag before
                    # strip() discards it, or phone photos end up sideways.
                    img.auto_orient()
                    img.strip()
                    if output_type not in ["gif", "webp"]:
                        # Extract first frame for non-animated formats
                        first_frame = img.sequence[0]  # type: ignore
                        with Image(image=first_frame) as first_frame_img, first_frame_img.convert(output_type) as converted:
                            converted.save(filename=tmp_output)
                    else:
                        # Coalesce frames to ensure consistent dimensions for animated images
                        # Required for WebP which doesn't support variable frame sizes
                        img.coalesce()
                        with img.convert(output_type) as converted:
                            converted.save(filename=tmp_output)
                storage.upload_from_path(tmp_output, output_filename)
            finally:
                if os.path.exists(tmp_output):
                    os.remove(tmp_output)
    except MissingDelegateError:
        error = "Invalid Filetype"
    finally:
        if os.path.exists(tmp_filepath):
            os.remove(tmp_filepath)
        gc.collect()

    return error
