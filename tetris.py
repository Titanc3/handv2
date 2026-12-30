# Tetris for MicroPython on a 128x128 SH1107 OLED
# Needs sh1107.py from https://github.com/peter-l5/SH1107 on the board.
#
# Buttons connect a GPIO to GND (internal pull-ups are used).

from machine import Pin, I2C
import random
import time
import sh1107

# ---------------------------------------------------------------- settings
# Defaults are for a Raspberry Pi Pico. Change them to match your wiring.
USE_SPI = True

I2C_ID, PIN_SCL, PIN_SDA = 0, 5, 4
I2C_FREQ = 400_000

SPI_ID, PIN_SCK, PIN_MOSI = 1, 4, 6
PIN_DC, PIN_RES, PIN_CS = 21, 20, 7

PIN_LEFT, PIN_RIGHT, PIN_ROTATE, PIN_DOWN, PIN_DROP = 0, 3, 8, 9, 10
PIN_PAUSE = None        # set to a GPIO number to add a pause button

ROTATION = 0           # 90 or 270 update fastest; 0 and 180 also work
CONTRAST = 128          # 0-255
SHOW_GHOST = True       # dots showing where the piece will land
HISCORE_FILE = "tetris_hi.txt"

# ------------------------------------------------------------------ layout
COLS, ROWS, CELL = 10, 20, 6
BX, BY = 3, 4           # top-left of the 60x120 playfield
PX = 69                 # left edge of the side panel

# ------------------------------------------------------------------ timing
FALL_MS = (800, 700, 600, 500, 400, 320, 250, 190, 140, 100, 80, 65, 50)
SOFT_MS = 40            # soft drop speed
LOCK_MS = 500           # time to slide a landed piece before it locks
MAX_LOCK_RESETS = 15
DEBOUNCE_MS = 20
REPEAT_DELAY_MS = 180   # hold left/right: delay, then repeat rate
REPEAT_MS = 50
LINE_SCORE = (0, 100, 300, 500, 800)

# ------------------------------------------------------------------ pieces
def _rotations(size, cells):
    out = []
    for _ in range(4):
        out.append(tuple(cells))
        cells = [(size - 1 - y, x) for x, y in cells]
    return out

SHAPES = (
    _rotations(4, [(0, 1), (1, 1), (2, 1), (3, 1)]),    # I
    _rotations(2, [(0, 0), (1, 0), (0, 1), (1, 1)]),    # O
    _rotations(3, [(1, 0), (0, 1), (1, 1), (2, 1)]),    # T
    _rotations(3, [(1, 0), (2, 0), (0, 1), (1, 1)]),    # S
    _rotations(3, [(0, 0), (1, 0), (1, 1), (2, 1)]),    # Z
    _rotations(3, [(0, 0), (0, 1), (1, 1), (2, 1)]),    # J
    _rotations(3, [(2, 0), (0, 1), (1, 1), (2, 1)]),    # L
)
# offsets tried, in order, when a rotation is blocked
KICKS = ((0, 0), (-1, 0), (1, 0), (0, -1), (-2, 0), (2, 0), (0, -2))
FULL_ROW = (1 << COLS) - 1


class Button:
    """Debounced active-low button with optional auto-repeat."""

    def __init__(self, pin, repeat=False):
        self.pin = Pin(pin, Pin.IN, Pin.PULL_UP)
        self.repeat = repeat
        self.down = False
        self.changed = time.ticks_ms()
        self.next = 0

    def pressed(self, now):
        """True once per press, and again for each auto-repeat."""
        raw = not self.pin.value()
        if raw != self.down:
            if time.ticks_diff(now, self.changed) >= DEBOUNCE_MS:
                self.down = raw
                self.changed = now
                self.next = time.ticks_add(now, REPEAT_DELAY_MS)
                return raw
        elif raw and self.repeat and time.ticks_diff(now, self.next) >= 0:
            self.next = time.ticks_add(now, REPEAT_MS)
            return True
        return False


class Tetris:
    def __init__(self, display):
        self.d = display
        self.left = Button(PIN_LEFT, True)
        self.right = Button(PIN_RIGHT, True)
        self.rotate = Button(PIN_ROTATE)
        self.soft = Button(PIN_DOWN)
        self.drop = Button(PIN_DROP)
        self.pause = Button(PIN_PAUSE) if PIN_PAUSE is not None else None
        self.buttons = [b for b in (self.left, self.right, self.rotate,
                                    self.soft, self.drop, self.pause) if b]
        self.frame = bytearray(COLS * ROWS)     # 0 empty, 1 block, 2 ghost
        self.shown = bytearray(COLS * ROWS)     # what is on the screen now
        self.best = self.load_best()
        self.reset()

    # ------------------------------------------------------------ hi-score
    def load_best(self):
        try:
            with open(HISCORE_FILE) as f:
                return int(f.read())
        except (OSError, ValueError):
            return 0

    def save_best(self):
        try:
            with open(HISCORE_FILE, "w") as f:
                f.write(str(self.best))
        except OSError:
            pass                                # read-only filesystem

    # ---------------------------------------------------------- game logic
    def reset(self):
        self.board = [0] * ROWS                 # one bitmask per row
        self.score = self.lines = 0
        self.level = 1
        self.over = False
        self.bag = []
        self.next_kind = self.draw_from_bag()
        self.spawn()

    def draw_from_bag(self):
        # every piece appears once per bag of 7
        if not self.bag:
            self.bag = list(range(7))
        return self.bag.pop(random.randrange(len(self.bag)))

    def spawn(self):
        self.kind = self.next_kind
        self.next_kind = self.draw_from_bag()
        self.rot = 0
        self.x = 4 if self.kind == 1 else 3
        self.y = -1 if self.kind == 0 else 0
        self.lowest = self.y
        self.resets = 0
        self.lock_at = None
        self.soft_on = False                    # needs a fresh press
        self.fall_at = time.ticks_add(time.ticks_ms(), self.fall_ms())
        if not self.fits(self.x, self.y, self.rot):
            self.over = True

    def fall_ms(self):
        return FALL_MS[min(self.level, len(FALL_MS)) - 1]

    def fits(self, px, py, rot):
        board = self.board
        for cx, cy in SHAPES[self.kind][rot]:
            x = px + cx
            y = py + cy
            if x < 0 or x >= COLS or y >= ROWS:
                return False
            if y >= 0 and board[y] >> x & 1:
                return False
        return True

    def moved(self, now):
        # moving a landed piece restarts its lock timer, a limited number of times
        if self.lock_at is not None and self.resets < MAX_LOCK_RESETS:
            self.resets += 1
            self.lock_at = time.ticks_add(now, LOCK_MS)

    def shift(self, dx, now):
        if self.fits(self.x + dx, self.y, self.rot):
            self.x += dx
            self.moved(now)
            return True
        return False

    def turn(self, now):
        rot = (self.rot + 1) & 3
        for dx, dy in KICKS:
            if self.fits(self.x + dx, self.y + dy, rot):
                self.x += dx
                self.y += dy
                self.rot = rot
                self.moved(now)
                return True
        return False

    def landing_y(self):
        y = self.y
        while self.fits(self.x, y + 1, self.rot):
            y += 1
        return y

    def lock(self):
        for cx, cy in SHAPES[self.kind][self.rot]:
            y = self.y + cy
            if y < 0:                           # locked above the top
                self.over = True
            else:
                self.board[y] |= 1 << (self.x + cx)
        if self.over:
            return
        full = [y for y in range(ROWS) if self.board[y] == FULL_ROW]
        if full:
            self.flash(full)
            for y in full:
                self.board.pop(y)
                self.board.insert(0, 0)
            self.score += LINE_SCORE[len(full)] * self.level
            self.lines += len(full)
            self.level = self.lines // 10 + 1
        self.spawn()
        self.draw_panel()

    def step(self, now):
        """Advance the game. Returns True if the screen needs redrawing."""
        dirty = False
        if self.left.pressed(now):
            dirty |= self.shift(-1, now)
        if self.right.pressed(now):
            dirty |= self.shift(1, now)
        if self.rotate.pressed(now):
            dirty |= self.turn(now)

        if self.soft.pressed(now):
            self.soft_on = True
            self.fall_at = now
        if not self.soft.down:
            self.soft_on = False

        if self.drop.pressed(now):
            y = self.landing_y()
            self.score += 2 * (y - self.y)
            self.y = y
            self.lock()
            return True

        if self.fits(self.x, self.y + 1, self.rot):
            if time.ticks_diff(now, self.fall_at) >= 0:
                self.y += 1
                delay = self.fall_ms()
                if self.soft_on:
                    self.score += 1
                    delay = min(delay, SOFT_MS)
                self.fall_at = time.ticks_add(now, delay)
                if self.y > self.lowest:
                    self.lowest = self.y
                    self.resets = 0
                    self.lock_at = None
                dirty = True
        elif self.lock_at is None:
            self.lock_at = time.ticks_add(now, LOCK_MS)
        elif time.ticks_diff(now, self.lock_at) >= 0:
            self.lock()
            dirty = True
        return dirty

    # ------------------------------------------------------------- drawing
    def draw_cell(self, x, y, value):
        sx = BX + x * CELL
        sy = BY + y * CELL
        d = self.d
        d.fill_rect(sx, sy, CELL, CELL, 0)
        if value == 1:
            d.fill_rect(sx, sy, CELL - 1, CELL - 1, 1)
        elif value == 2:
            d.fill_rect(sx + 2, sy + 2, 2, 2, 1)

    def draw_board(self, piece=True):
        # Redraw only cells that changed, so show() sends few display pages.
        frame = self.frame
        i = 0
        for row in self.board:
            for x in range(COLS):
                frame[i] = row >> x & 1
                i += 1
        if piece:
            cells = SHAPES[self.kind][self.rot]
            if SHOW_GHOST:
                self.stamp(cells, self.landing_y(), 2)
            self.stamp(cells, self.y, 1)
        shown = self.shown
        for i in range(COLS * ROWS):
            if frame[i] != shown[i]:
                shown[i] = frame[i]
                self.draw_cell(i % COLS, i // COLS, frame[i])

    def stamp(self, cells, py, value):
        for cx, cy in cells:
            if py + cy >= 0:
                self.frame[(py + cy) * COLS + self.x + cx] = value

    def draw_panel(self):
        d = self.d
        d.fill_rect(PX, 14, 59, 16, 0)
        for cx, cy in SHAPES[self.next_kind][0]:
            if self.next_kind == 0:
                cy -= 1
            d.fill_rect(PX + cx * 7, 15 + cy * 7, 6, 6, 1)
        self.draw_score()
        for y, value in ((82, self.lines), (110, self.level)):
            d.fill_rect(PX, y, 59, 8, 0)
            d.text(str(value), PX, y, 1)

    def draw_score(self):
        self.d.fill_rect(PX, 54, 59, 8, 0)
        self.d.text(str(self.score), PX, 54, 1)

    def draw_all(self):
        d = self.d
        d.fill(0)
        d.rect(BX - 2, BY - 2, COLS * CELL + 3, ROWS * CELL + 3, 1)
        d.text("NEXT", PX, 4, 1)
        d.text("SCORE", PX, 44, 1)
        d.text("LINES", PX, 72, 1)
        d.text("LEVEL", PX, 100, 1)
        for i in range(COLS * ROWS):
            self.shown[i] = 0                   # the field is now blank
        self.draw_board()
        self.draw_panel()
        d.show()

    def flash(self, rows):
        self.draw_board(piece=False)
        for i in range(4):
            for y in rows:
                self.d.fill_rect(BX, BY + y * CELL, COLS * CELL - 1,
                                 CELL - 1, i & 1)
            self.d.show()
            time.sleep_ms(50)
        for y in rows:                          # force these rows to redraw
            for x in range(COLS):
                self.shown[y * COLS + x] = 255

    def message(self, *lines):
        """Boxed text over the playfield (7 characters per line at most)."""
        h = len(lines) * 10 + 6
        y = BY + (ROWS * CELL - h) // 2
        self.d.fill_rect(BX - 1, y, COLS * CELL + 1, h, 0)
        self.d.hline(BX - 1, y, COLS * CELL + 1, 1)
        self.d.hline(BX - 1, y + h - 1, COLS * CELL + 1, 1)
        for i, s in enumerate(lines):
            self.d.text(s, BX + (COLS * CELL - 8 * len(s)) // 2,
                        y + 4 + i * 10, 1)
        self.d.show()

    # --------------------------------------------------------- main screens
    def wait_button(self):
        while True:
            now = time.ticks_ms()
            hit = False
            for b in self.buttons:              # poll all to keep state fresh
                if b.pressed(now) and not b.repeat:
                    hit = True
            if hit:
                return
            time.sleep_ms(5)

    def title(self):
        d = self.d
        d.fill(0)
        d.rect(0, 0, 128, 128, 1)
        for i, kind in enumerate((2, 0, 3)):
            for cx, cy in SHAPES[kind][0]:
                d.fill_rect(16 + i * 36 + cx * 8, 14 + cy * 8, 7, 7, 1)
        d.text("T E T R I S", 20, 48, 1)
        best = "BEST " + str(self.best)
        d.text(best, (128 - 8 * len(best)) // 2, 70, 1)
        d.text("PRESS ROTATE", 16, 96, 1)
        d.show()
        self.wait_button()
        random.seed(time.ticks_us())            # human timing as the seed

    def play(self):
        self.reset()
        self.draw_all()
        while not self.over:
            now = time.ticks_ms()
            if self.pause and self.pause.pressed(now):
                self.message("PAUSED")
                self.wait_button()
                self.draw_all()
                now = time.ticks_ms()
                self.fall_at = time.ticks_add(now, self.fall_ms())
                if self.lock_at is not None:
                    self.lock_at = time.ticks_add(now, LOCK_MS)
            score = self.score
            if self.step(now):
                self.draw_board()
                if self.score != score:
                    self.draw_score()
                self.d.show()
            time.sleep_ms(2)

        if self.score > self.best:
            self.best = self.score
            self.save_best()
            self.message("GAME", "OVER", "", "NEW", "BEST!")
        else:
            self.message("GAME", "OVER")
        time.sleep_ms(800)                      # ignore leftover mashing
        self.wait_button()

    def run(self):
        self.title()
        while True:
            self.play()


def make_display():
    if USE_SPI:
        from machine import SPI
        spi = SPI(SPI_ID, baudrate=10_000_000, sck=Pin(PIN_SCK),
                  mosi=Pin(PIN_MOSI))
        display = sh1107.SH1107_SPI(128, 128, spi, Pin(PIN_DC), Pin(PIN_RES),
                                    Pin(PIN_CS), rotate=ROTATION)
    else:
        i2c = I2C(I2C_ID, scl=Pin(PIN_SCL), sda=Pin(PIN_SDA), freq=I2C_FREQ)
        found = [a for a in i2c.scan() if a in (0x3C, 0x3D)]
        if not found:
            raise OSError("No SH1107 at 0x3C/0x3D - check wiring and pins")
        display = sh1107.SH1107_I2C(128, 128, i2c, address=found[0],
                                    rotate=ROTATION)
    display.contrast(CONTRAST)                  # the driver starts at 0
    return display


def main():
    display = make_display()
    try:
        Tetris(display).run()
    finally:                                    # Ctrl-C: blank the OLED
        display.poweroff()


if __name__ == "__main__":
    main()

