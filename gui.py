import time

from PIL import Image, ImageDraw, ImageFont
import applications.base_interface as base_interface
import applications.calculator as calculator
import applications.apps_panel as apps_panel
import applications.clock as clock
import applications.paint as paint
import applications.keyboard as keyboard
import applications.settings as settings
import perf

calc = calculator.calc(active=False)
clocks = clock.pane(active=False)
paint_app = paint.pane(active=False)
keyboard_app = keyboard.pane(active=False)
settings_app = settings.pane(active=False)

right_panel = base_interface.right_panel(active=True)
apps = apps_panel.panel(active=False)

HAND_ICON = Image.open('applications/resources/hand_icon.png').convert('RGBA')
FONT_PATH = "applications/resources/sans-serif.ttf"
_FONTS = {}


def _font(size):
    """Cache TTF objects: ImageFont.truetype() touches the disk on every call."""
    font = _FONTS.get(size)
    if font is None:
        font = ImageFont.truetype(FONT_PATH, size)
        _FONTS[size] = font
    return font

class gui_machine():
    messaging: bool =   True
    message: str = "Добро пожаловать!"
    message_color: list = (0,255,0,200)
    message_iteration: int = 0

    right_region: bool =  False
    middle_region: bool = False
    left_region: bool =   False

    right_region_coordinates: list =  [(900,800), (1100,1400)]
    middle_region_coordinates: list = [(700,800), (900,1400)]
    left_region_coordinates: list =   [(500,800), (700,1400)]
    all_region_coordinates: list =    [(500,800), (1100,1400)]

    def check_in_region(self, top_left, bottom_right, point):
        if (point[2] > top_left[1] and point[2] < bottom_right[1] and point[1] > top_left[0] and point[1] < bottom_right[0]): # Check if point coordinates inside the region
            return True
        else:
            return False

    def __init__(self):
        self.layers = []          # [(x, y, premultiplied BGR, inverse alpha)], GUI space
        self.outline = None       # (top_left, bottom_right) rectangle drawn per frame
        self.offset_left = 0      # eye_x = gui_x + offset_left
        self.offset_right = 0     # eye_x = gui_x + offset_right
        self._sprites = {}
        self._app_cache = {}
        self._message_key = None
        self._message_sprite = None
        # (name, object, re-render period in seconds; None = render once, cache forever)
        self._apps = (
            ("right_panel", right_panel, None),
            ("calc", calc, None),
            ("apps", apps, None),
            ("clock", clocks, 1.0),
            ("paint", paint_app, 0.0),
            ("keyboard", keyboard_app, None),
            ("settings", settings_app, 0.2),
        )

    def create_message(self,text, color):
        self.messaging = True
        self.message_iteration = 0
        self.message = text
        self.message_color = color

    def update (self, fingers, distance, xdegrees, config): # Build the overlay layers for this frame
        layers = self.layers = []
        self.outline = None
        if (xdegrees > 260):
            xdegrees = xdegrees - 360
        self.plus_pixels_by_x = int(xdegrees * 14.4)
        self.calculated_x = int(config["Customize"]["to_interface_range"])//2
        # Layers are authored in GUI space; the per-eye shift is applied at blit time.
        self.offset_left = self.calculated_x - self.plus_pixels_by_x
        self.offset_right = -self.calculated_x - self.plus_pixels_by_x
        now = time.perf_counter()

        if (self.messaging):
            if (self.message_iteration > 300):
                self.messaging = False
                self.message_iteration = 0
            else:
                self.message_iteration += 1
                layers.append(self._message_layer())

        if (len(fingers) > 20):
            self.controller(fingers, distance, config)
            layers.append((1150, 172) + self._sprite("hand_icon", HAND_ICON))

        for name, app, period in self._apps:
            if app.active:
                premul, inv3 = self._app_sprite(name, app, config, now, period)
                # destinations are dragged with predicted (float) landmarks -> must be ints for slicing
                layers.append((int(app.destination[0]), int(app.destination[1]), premul, inv3))

    def _sprite(self, key, image):
        """Premultiplied (BGR, inverse alpha) pair of a PIL sprite, cached by key."""
        entry = self._sprites.get(key)
        if entry is None:
            entry = perf.premultiply_rgba(image)
            self._sprites[key] = entry
        return entry

    def _app_sprite(self, name, app, config, now, period):
        """Re-render an interface element only when its content can have changed."""
        entry = self._app_cache.get(name)
        if entry is None or (period is not None and now - entry[0] >= period):
            image = app.main(config) if name == "settings" else app.main()
            entry = (now,) + perf.premultiply_rgba(image)
            self._app_cache[name] = entry
        return entry[1], entry[2]

    def _message_layer(self):
        """Bake the notification text into a small sprite (was a 1440x1440 text draw)."""
        key = (self.message, self.message_color)
        if key != self._message_key:
            font = _font(45)
            probe = ImageDraw.Draw(Image.new('RGBA', (8, 8)))
            left, top, right, bottom = probe.textbbox((0, 0), self.message, font=font)
            image = Image.new('RGBA', (max(right, 1) + 6, max(bottom, 1) + 6), (0, 0, 0, 0))
            ImageDraw.Draw(image).text((3 - left, 3 - top), self.message, self.message_color, font=font)
            self._message_key = key
            self._message_sprite = perf.premultiply_rgba(image)
        return (1480//2, 200) + self._message_sprite

    def controller(self, fingers, distance, config): # Get fingers positions and check interface

        big_finger_coordinates = fingers[4] # Большой палец (координаты)
        index_finger_coordinates = list(fingers[int(config["Customize"]["index_finger"])]) # Указательный палец (копия: ниже меняем x)
        middle_finger_coordinates = fingers[12] # Средний палец (координаты) 
        ring_finger_coordinates = fingers[16] # Безымянный палец (координаты)
        pinky_finger_coordinates = fingers[20] # Мизинец (координаты)
        index_finger_coordinates[1]-= self.calculated_x - self.plus_pixels_by_x
        #if (abs(big_finger_coordinates[1] - index_finger_coordinates[1]) < 60 and abs(big_finger_coordinates[2] - index_finger_coordinates[2]) < 60): # Check, if index finger near the big finger
        if (self.check_in_region(self.all_region_coordinates[0], self.all_region_coordinates[1], index_finger_coordinates)):
            
            self.outline = self.all_region_coordinates
            
            if (self.check_in_region(self.right_region_coordinates[0], self.right_region_coordinates[1], index_finger_coordinates) and not self.right_region):
                self.right_region = True
            if (self.check_in_region(self.middle_region_coordinates[0], self.middle_region_coordinates[1], index_finger_coordinates) and not self.middle_region and self.right_region):
                self.middle_region = True 
            if (self.check_in_region(self.left_region_coordinates[0], self.left_region_coordinates[1], index_finger_coordinates) and not self.left_region and self.middle_region and self.right_region):
                self.left_region = True
        else:
            self.right_region = False
            self.middle_region = False
            self.left_region = False

        if (self.right_region and self.middle_region and self.left_region):
            right_panel.active = not right_panel.active
            self.right_region = False
            self.middle_region = False
            self.left_region = False

        if (abs(big_finger_coordinates[1]-(self.calculated_x- self.plus_pixels_by_x) - index_finger_coordinates[1]) < 60 and abs(big_finger_coordinates[2] - index_finger_coordinates[2]) < 60): # Check, if index finger near the big finger
        # if index near big.
            if (self.check_in_region(calc.destination, [calc.destination[0] + calc.size[0], calc.destination[1] + calc.size[1]], index_finger_coordinates) and calc.active): # Check, if index finger inside the clocks
                calc.destination = [index_finger_coordinates[1]-calc.size[0]//2, index_finger_coordinates[2]-calc.size[1]//2] # Set the center of clocks to the index finger
            elif (self.check_in_region(clocks.destination, [clocks.destination[0] + clocks.size[0], clocks.destination[1] + clocks.size[1]], index_finger_coordinates) and clocks.active): # Check, if index finger inside the clocks
                clocks.destination = [index_finger_coordinates[1]-clocks.size[0]//2, index_finger_coordinates[2]-clocks.size[1]//2] # Set the center of clocks to the index finger
            elif (self.check_in_region(paint_app.destination, [paint_app.destination[0] + paint_app.size[0], paint_app.destination[1] + paint_app.size[1]], index_finger_coordinates) and paint_app.active): # Check, if index finger inside the clocks
                paint_app.destination = [index_finger_coordinates[1]-paint_app.size[0]//2, index_finger_coordinates[2] - paint_app.size[1] + 50] # Set the center of clocks to the index finger
            elif (self.check_in_region(keyboard_app.destination, [keyboard_app.destination[0] + keyboard_app.size[0], keyboard_app.destination[1] + keyboard_app.size[1]], index_finger_coordinates) and keyboard_app.active): # Check, if index finger inside the clocks
                keyboard_app.destination = [index_finger_coordinates[1]-keyboard_app.size[0]//2, index_finger_coordinates[2] - keyboard_app.size[1]//2] # Set the center of clocks to the index finger
            elif (self.check_in_region(settings_app.destination, [settings_app.destination[0] + settings_app.size[0], settings_app.destination[1] + settings_app.size[1]], index_finger_coordinates) and settings_app.active): # Check, if index finger inside the clocks
                settings_app.destination = [index_finger_coordinates[1]-settings_app.size[0]//2, index_finger_coordinates[2] - settings_app.size[1]+50] # Set the center of clocks to the index finger
        
        elif (self.check_in_region(right_panel.destination, [right_panel.destination[0] + right_panel.size[0], right_panel.destination[1] + right_panel.size[1]], index_finger_coordinates) and right_panel.active): # Check, if index finger inside the clocks
                self.command_receiver(right_panel.controller([index_finger_coordinates[1]-right_panel.destination[0], index_finger_coordinates[2]-right_panel.destination[1]]))
        elif (self.check_in_region(apps.destination, [apps.destination[0] + apps.size[0], apps.destination[1] + apps.size[1]], index_finger_coordinates) and apps.active): # Check, if index finger inside the clocks
                self.command_receiver(apps.controller([index_finger_coordinates[1]-apps.destination[0], index_finger_coordinates[2]-apps.destination[1]]))
        elif (self.check_in_region(paint_app.destination, [paint_app.destination[0] + paint_app.size[0], paint_app.destination[1] + paint_app.size[1]], index_finger_coordinates) and paint_app.active): # Check, if index finger inside the clocks
            self.command_receiver(paint_app.controller([index_finger_coordinates[1]-paint_app.destination[0], index_finger_coordinates[2]-paint_app.destination[1]]))
        elif (self.check_in_region(keyboard_app.destination, [keyboard_app.destination[0] + keyboard_app.size[0], keyboard_app.destination[1] + keyboard_app.size[1]], index_finger_coordinates) and keyboard_app.active): # Check, if index finger inside the clocks
            self.command_receiver(keyboard_app.controller([index_finger_coordinates[1]-keyboard_app.destination[0], index_finger_coordinates[2]-keyboard_app.destination[1]]))
        elif (self.check_in_region(settings_app.destination, [settings_app.destination[0] + settings_app.size[0], settings_app.destination[1] + settings_app.size[1]], index_finger_coordinates) and settings_app.active): # Check, if index finger inside the clocks
            self.command_receiver(settings_app.controller([index_finger_coordinates[1]-settings_app.destination[0], index_finger_coordinates[2]-settings_app.destination[1]], config))


    def command_receiver(self, command):
        match command:
            case "run_calc":
                calc.active = not calc.active
            case "run_appspanel":
                apps.active = not apps.active
            case "run_keyboard":
                keyboard_app.active = not keyboard_app.active
            case "run_video":
                self.create_message("Пока не работает", (255,0,0,255))
            case "run_compose":
                paint_app.active = not paint_app.active
            case "run_clock":
                clocks.active = not clocks.active
            case "run_computer":
                self.create_message("Пока не работает", (255,0,0,255))
            case "run_folder":
                self.create_message("Пока не работает", (255,0,0,255))
            case "run_settings":
                settings_app.active = not settings_app.active

            case "not_working":
                self.create_message("Пока не работает", (255,0,0,255))
            case "exit":
                exit()
            case _:
                pass

