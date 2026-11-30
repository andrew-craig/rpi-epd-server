#!/usr/bin/env python3
"""
Display Client for Bush Display
Lightweight Flask API server that receives uploaded images and displays them on e-ink hardware.
Provides /api/display endpoint that accepts multipart file uploads.
"""

import logging
import os
import time
from io import BytesIO

from dotenv import load_dotenv
from flask import Flask, jsonify, request
from PIL import Image, ImageDraw, ImageFont

from epd import EPD
from logger import setup_logging

# Load environment variables from .env file
load_dotenv()

# Configure JSON logging
setup_logging()
logger = logging.getLogger(__name__)

# Initialize Flask app
app = Flask(__name__)

# Global client instance - initialized at module level for Gunicorn compatibility
client = None


# Rotation applied to images whose orientation is swapped relative to the display.
# PIL's rotate() treats positive angles as counter-clockwise.
ROTATION_ANGLES = {"cw": -90, "ccw": 90}
DEFAULT_ROTATION_DIRECTION = "cw"

# Accepted spellings for boolean environment variables
TRUE_VALUES = ("1", "true", "yes", "on")
FALSE_VALUES = ("0", "false", "no", "off", "")

# Supported grayscale modes and the exact pixel values the Waveshare 4-gray
# driver (getbuffer_4Gray) maps correctly: black, dark gray, light gray, white.
SUPPORTED_GRAY_LEVELS = (2, 4)
DEFAULT_GRAY_LEVELS = 2
FOUR_GRAY_VALUES = (0x00, 0x80, 0xC0, 0xFF)
FOUR_GRAY_DRIVER_METHODS = ("init_4Gray", "getbuffer_4Gray", "display_4Gray")


class DisplayClient:
    """Manages e-ink display updates from generated images."""

    def __init__(self):
        """Initialize display client."""
        self._DISPLAY_OFFSET_X = int(os.environ.get("DISPLAY_OFFSET_X", 0))
        self._DISPLAY_OFFSET_Y = int(os.environ.get("DISPLAY_OFFSET_Y", 0))
        self._BACKGROUND_COLOUR = (255, 255, 255)
        self._ROTATION_DIRECTION = self._read_rotation_direction()
        self._ROTATE_180 = self._read_rotate_180()
        self.epd = EPD()
        self._GRAY_LEVELS = self._read_gray_levels()

        logger.info(
            f"Display client initialized with dimensions {self.epd.width}x{self.epd.height}, "
            f"rotation direction {self._ROTATION_DIRECTION}, rotate 180 {self._ROTATE_180}, "
            f"{self._GRAY_LEVELS} gray levels"
        )

    @staticmethod
    def _read_rotate_180():
        """
        Read DISPLAY_ROTATE_180 from the environment.

        Returns:
            True if the display is mounted upside down. Invalid values fall back
            to False with a warning.
        """
        value = os.environ.get("DISPLAY_ROTATE_180", "false")
        normalized = value.strip().lower()
        if normalized in TRUE_VALUES:
            return True
        if normalized not in FALSE_VALUES:
            logger.warning(f"Invalid DISPLAY_ROTATE_180 '{value}', expected true or false; using false")
        return False

    @staticmethod
    def _read_rotation_direction():
        """
        Read DISPLAY_ROTATION_DIRECTION from the environment.

        Returns:
            "cw" or "ccw". Invalid values fall back to the default with a warning.
        """
        value = os.environ.get("DISPLAY_ROTATION_DIRECTION", DEFAULT_ROTATION_DIRECTION)
        direction = value.strip().lower()
        if direction not in ROTATION_ANGLES:
            logger.warning(
                f"Invalid DISPLAY_ROTATION_DIRECTION '{value}', expected one of "
                f"{sorted(ROTATION_ANGLES)}; using '{DEFAULT_ROTATION_DIRECTION}'"
            )
            direction = DEFAULT_ROTATION_DIRECTION
        return direction

    def _read_gray_levels(self):
        """
        Read DISPLAY_GRAY_LEVELS from the environment and check driver support.

        Returns:
            2 or 4. Falls back to 2 with a warning if the value is invalid or the
            EPD driver does not provide the 4-gray methods.
        """
        value = os.environ.get("DISPLAY_GRAY_LEVELS", str(DEFAULT_GRAY_LEVELS))
        try:
            levels = int(value)
        except ValueError:
            levels = None
        if levels not in SUPPORTED_GRAY_LEVELS:
            logger.warning(
                f"Invalid DISPLAY_GRAY_LEVELS '{value}', expected one of "
                f"{list(SUPPORTED_GRAY_LEVELS)}; using {DEFAULT_GRAY_LEVELS}"
            )
            return DEFAULT_GRAY_LEVELS

        if levels == 4:
            missing = [m for m in FOUR_GRAY_DRIVER_METHODS if not hasattr(self.epd, m)]
            if missing:
                logger.warning(
                    f"EPD driver does not support 4 gray levels (missing {missing}); "
                    f"falling back to 2"
                )
                return 2

        return levels

    def prepare_image(self, uploaded_image):
        """
        Prepare uploaded image for display by compositing it onto canvas with offset.

        Args:
            uploaded_image: PIL.Image to prepare

        Returns:
            PIL.Image ready for display
        """
        size = (self.epd.width, self.epd.height)

        # Get dimensions of uploaded image
        fetched_width, fetched_height = uploaded_image.size
        logger.info(f"Uploaded image dimensions: {fetched_width}x{fetched_height}")

        # Compose the image as the viewer should see it, on a display-sized canvas
        content = Image.new("RGB", size, self._BACKGROUND_COLOUR)

        # Check if image fits within display dimensions
        if (
            fetched_width <= self.epd.width
            and fetched_height <= self.epd.height
        ):
            content.paste(uploaded_image, (0, 0))
        elif (
            fetched_width <= self.epd.height
            and fetched_height <= self.epd.width
        ):
            # If image is rotated, rotate it back to fit display dimensions
            uploaded_image = uploaded_image.rotate(
                ROTATION_ANGLES[self._ROTATION_DIRECTION], expand=True
            )
            content.paste(uploaded_image, (0, 0))
            logger.info(f"Rotated image 90 degrees {self._ROTATION_DIRECTION}")
        else:
            logger.warning(
                f"Image too large ({fetched_width}x{fetched_height}) for display "
                f"({self.epd.width}x{self.epd.height}), returning blank canvas"
            )
            return content

        # Turn the whole composition over for displays mounted upside down
        if self._ROTATE_180:
            content = content.rotate(180)
            logger.info("Rotated image 180 degrees for upside-down mounting")

        # Apply the offset last, in the panel's own coordinates, so offsets found
        # with /api/calibrate stay valid whichever way up the display is mounted
        img = Image.new("RGB", size, self._BACKGROUND_COLOUR)
        img.paste(content, (self._DISPLAY_OFFSET_X, self._DISPLAY_OFFSET_Y))
        logger.info(
            f"Image pasted at offset ({self._DISPLAY_OFFSET_X}, {self._DISPLAY_OFFSET_Y})"
        )

        return img

    @staticmethod
    def _quantize_4gray(image):
        """
        Reduce an image to the four gray values the 4-gray driver expects.

        Uses Floyd-Steinberg dithering so gradients and photos keep their tone.

        Args:
            image: PIL.Image in any mode

        Returns:
            PIL.Image in mode "L" containing only FOUR_GRAY_VALUES
        """
        palette_image = Image.new("P", (1, 1))
        palette_image.putpalette([v for value in FOUR_GRAY_VALUES for v in (value,) * 3])

        # Image.Dither only exists in Pillow >= 9.1; older Raspberry Pi OS releases ship 8.x
        floyd_steinberg = getattr(Image, "Dither", Image).FLOYDSTEINBERG

        return (
            image.convert("RGB")
            .quantize(palette=palette_image, dither=floyd_steinberg)
            .convert("L")
        )

    def display_image(self, image):
        """
        Display image on e-ink screen.

        Args:
            image: PIL.Image to display
        """
        try:
            if self._GRAY_LEVELS == 4:
                logger.info("Initializing e-ink display in 4-gray mode")
                self.epd.init_4Gray()

                logger.info("Displaying image")
                quantized = self._quantize_4gray(image)
                self.epd.display_4Gray(self.epd.getbuffer_4Gray(quantized))
            else:
                logger.info("Initializing e-ink display")
                self.epd.init()

                logger.info("Displaying image")
                self.epd.display(self.epd.getbuffer(image))

            logger.info("Putting display to sleep")
            self.epd.sleep()

        except Exception as e:
            logger.error(f"Error displaying image: {e}")
            raise

    def clear(self):
        """
        Clear the e-ink screen to white.

        Uses the driver's own Clear() routine, which does a full refresh and
        removes ghosting. The display is always initialized in black-and-white
        mode for this, since Clear() writes 1-bit frame data even when
        DISPLAY_GRAY_LEVELS is 4. Drivers without Clear() fall back to
        displaying a blank white canvas.
        """
        try:
            if hasattr(self.epd, "Clear"):
                logger.info("Initializing e-ink display")
                self.epd.init()

                logger.info("Clearing display")
                self.epd.Clear()

                logger.info("Putting display to sleep")
                self.epd.sleep()
            else:
                logger.warning("EPD driver has no Clear() method; displaying blank canvas")
                blank = Image.new(
                    "RGB", (self.epd.width, self.epd.height), self._BACKGROUND_COLOUR
                )
                self.display_image(blank)

            logger.info("Display cleared successfully")

        except Exception as e:
            logger.error(f"Error clearing display: {e}")
            raise

    def display(self, uploaded_image):
        """
        Prepare and display an uploaded image.

        Args:
            uploaded_image: PIL.Image to display
        """
        logger.info("Processing image for display")

        try:
            # Prepare image with offset
            prepared_image = self.prepare_image(uploaded_image)

            # Display the image
            self.display_image(prepared_image)
            logger.info("Display updated successfully")

        except Exception as e:
            logger.error(f"Error displaying image: {e}")
            raise


def init_client():
    """Initialize the display client if not already initialized."""
    global client
    if client is None:
        logger.info("Initializing display client")
        client = DisplayClient()
    return client


@app.route("/api/display", methods=["POST"])
def api_display():
    """
    API endpoint to trigger display update.
    Expects multipart/form-data with 'image' file field.
    """
    try:
        # Check if file is present in request
        if "image" not in request.files:
            return jsonify({"error": "No image file provided"}), 400

        file = request.files["image"]

        # Check if file is empty
        if file.filename == "":
            return jsonify({"error": "Empty filename"}), 400

        logger.info(f"Received display request with image file: {file.filename}")

        # Read image from uploaded file
        image_data = file.read()
        uploaded_image = Image.open(BytesIO(image_data))
        logger.info("Successfully read image")

        # Call client.display with the uploaded image
        global client
        if client is None:
            logger.info("Display not initialized. Displaying image failed.")

            return jsonify({"error": "Display client not initialized"}), 500

        client.display(uploaded_image)

        return jsonify(
            {"success": True, "message": "Display updated successfully"}
        ), 200

    except Exception as e:
        logger.error(f"Error in /api/display endpoint: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/clear", methods=["POST"])
def api_clear():
    """
    API endpoint to clear the display to white.
    Takes no parameters.
    """
    try:
        global client
        if client is None:
            logger.warning("Display not initialized for clear request")
            return jsonify({"error": "Display client not initialized"}), 500

        logger.info("Received clear request")
        client.clear()

        return jsonify(
            {"success": True, "message": "Display cleared successfully"}
        ), 200

    except Exception as e:
        logger.error(f"Error in /api/clear endpoint: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/api/dimension", methods=["GET"])
def api_dimension():
    """
    API endpoint to get EPD dimensions.
    Returns the width and height of the currently initialized EPD.
    """
    try:
        global client
        if client is None or client.epd is None:
            logger.warning("EPD not initialized for dimension request")
            return jsonify({"error": "EPD not initialized"}), 500

        width = client.epd.width
        height = client.epd.height

        logger.info(f"Returning EPD dimensions: {width}x{height}")
        return jsonify({"width": width, "height": height}), 200

    except Exception as e:
        logger.error(f"Error in /api/dimension endpoint: {e}")
        return jsonify({"error": str(e)}), 500


def _draw_calibration_frame(width, height, offset):
    """
    Draw a calibration frame with outward-pointing corner arrows and centered offset number.

    Args:
        width: Display width in pixels.
        height: Display height in pixels.
        offset: Current calibration offset (arrows move inward by this many pixels).

    Returns:
        PIL.Image with the calibration pattern.
    """
    img = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    line_width = 2
    wing = 10
    shaft = 7

    # Top-left: arrow tip at (offset, offset), wings along top and left edges
    tl = (offset, offset)
    draw.line([tl, (offset + wing, offset)], fill=0, width=line_width)
    draw.line([tl, (offset, offset + wing)], fill=0, width=line_width)
    draw.line([(offset + shaft, offset + shaft), tl], fill=0, width=line_width)

    # Top-right: arrow tip at (width-1-offset, offset)
    tr = (width - 1 - offset, offset)
    draw.line([tr, (tr[0] - wing, offset)], fill=0, width=line_width)
    draw.line([tr, (tr[0], offset + wing)], fill=0, width=line_width)
    draw.line([(tr[0] - shaft, offset + shaft), tr], fill=0, width=line_width)

    # Bottom-left: arrow tip at (offset, height-1-offset)
    bl = (offset, height - 1 - offset)
    draw.line([bl, (offset + wing, bl[1])], fill=0, width=line_width)
    draw.line([bl, (offset, bl[1] - wing)], fill=0, width=line_width)
    draw.line([(offset + shaft, bl[1] - shaft), bl], fill=0, width=line_width)

    # Bottom-right: arrow tip at (width-1-offset, height-1-offset)
    br = (width - 1 - offset, height - 1 - offset)
    draw.line([br, (br[0] - wing, br[1])], fill=0, width=line_width)
    draw.line([br, (br[0], br[1] - wing)], fill=0, width=line_width)
    draw.line([(br[0] - shaft, br[1] - shaft), br], fill=0, width=line_width)

    # Draw centered offset number
    font = ImageFont.load_default()
    text = str(offset)
    bbox = draw.textbbox((0, 0), text, font=font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    draw.text(
        ((width - text_w) // 2, (height - text_h) // 2),
        text,
        fill=0,
        font=font,
    )

    return img


def _calibrate(display_client, iterations=20, interval=10):
    """
    Run a blocking calibration sequence on the e-ink display.

    Args:
        display_client: DisplayClient instance.
        iterations: Number of frames to display.
        interval: Seconds between refreshes.
    """
    width = display_client.epd.width
    height = display_client.epd.height

    for i in range(iterations):
        logger.info(f"Calibration iteration {i}/{iterations - 1}")
        frame = _draw_calibration_frame(width, height, i)
        display_client.display_image(frame)
        if i < iterations - 1:
            time.sleep(interval)


@app.route("/api/calibrate", methods=["POST"])
def api_calibrate():
    """
    API endpoint to run display calibration.
    Displays 20 frames with corner arrows moving inward, 10 seconds apart.
    """
    try:
        global client
        if client is None:
            logger.warning("Display not initialized for calibration request")
            return jsonify({"error": "Display client not initialized"}), 500

        logger.info("Starting display calibration")
        _calibrate(client)
        logger.info("Display calibration complete")

        return jsonify({
            "success": True,
            "message": "Calibration complete",
            "iterations": 20,
        }), 200

    except Exception as e:
        logger.error(f"Error in /api/calibrate endpoint: {e}")
        return jsonify({"error": str(e)}), 500


def main():
    """Entry point for display client."""

    # Ensure client is initialized (already done at module level, but safe to call again)
    init_client()

    # Get configuration from environment
    host = os.environ.get("FLASK_HOST", "0.0.0.0")
    port = int(os.environ.get("FLASK_PORT", 5000))

    logger.info(f"Starting Flask API server on {host}:{port}")

    # Start Flask server
    app.run(host=host, port=port, debug=False)


# Initialize client when module is loaded (for Gunicorn compatibility)
init_client()

if __name__ == "__main__":
    main()
