// Edge Home touch panel v2.0: Arduino Uno + 2.4" MCUFRIEND TFT shield (ILI9341, 320x240, RESISTIVE touch).
//
// The Uno owns the screen and the touch handling. A small service on the Raspberry Pi (USB serial, 115200 baud)
// sends state and receives the user's actions. The Uno holds no secrets and talks to no network: on the Admin tab it
// only reports which key was pressed (the PIN is checked on the Pi) and draws the lines the Pi gives it.
//
// Libraries: Adafruit GFX, MCUFRIEND_kbv. (The touch panel is read here, so Adafruit TouchScreen is not needed.)
//
// Screens: Home (device tiles) and Scenes, 6 at a time, swipe up or down to scroll; System; Admin (PIN); and a Touch
// test (touch the screen during the splash, or tap "Test" on the System screen).
//
// Serial protocol, one line per message ('\n' terminated, at most 47 characters).
//   Pi -> Uno
//     PING [n]            -> PONG; with a number, `PONG n d` after the next tile redraw (d = 1) or 400 ms (d = 0)
//     T hh:mm             clock
//     DN n g off          n devices, list generation g (0..255), the window starts at device off
//     D s t st r name     window slot s (0..5). t: L O F C S K X; st: 1 on, 0 off, u unknown; r: 1 = hold to confirm
//     V s text            value text for slot s (up to 6 characters); empty clears it
//     SN n off / S s name scene count and window / window slot s
//     Y l v s p u         status: llm, vlm, speech (1 ok, 0 down, 2 unknown), p pending, u 1 live updates, 0 polling
//     TOAST text          short message in the header for 2.5 s (up to 16 characters)
//     AK message          Admin: show the keypad (locked)
//     AS n off g title    Admin: unlocked list of n rows, window at off, generation g
//     AR s kc text        Admin row s (0..4): k = . > H B _ (s t h = . > H in small print), c = w g r o d
//   Uno -> Pi
//     HELLO panel1 v2     at boot and when the link comes back, followed by SYNC
//     SYNC                "send me everything"
//     HB                  heartbeat every 5 s
//     A T i g / A S i g   toggle device i / run scene i (i counts from the start of the list, g = generation shown)
//     W D|S|A off         scrolled: send the window that starts at off
//     N / X               the Admin tab was opened / left
//     K c                 keypad key: 0-9, < (delete), > (OK)
//     R s g / H s g       Admin row s tapped / held 1 s, g = generation shown when the finger went down
//     G / Q               Admin: back / lock
//     TL n                touch sensitivity changed (0 low, 1 normal, 2 high)
//     CAL.. / TST..       calibration result / touch test readings
//   An unknown state is never shown as a stale value: when the link drops, every device shows OFFLINE.

#include <Adafruit_GFX.h>
#include <MCUFRIEND_kbv.h>
#include <EEPROM.h>

#define BAUD 115200

// ---- touch wiring and calibration (values from the working bridge sketch; use the touch test to check them) ----
#define TOUCH_SET_B 0   // set to 1 if touch does nothing: uses the swapped pin set from the diagnostic
#if TOUCH_SET_B
const uint8_t XP = 7, XM = A1, YP = A2, YM = 6;
#else
const uint8_t XP = 6, XM = A2, YP = A1, YM = 7;
#endif
// Calibration is measured on the device (2 crosshairs) and kept in EEPROM. raw.y is the horizontal axis, raw.x the vertical one.
int16_t cXa = 0, cYa = 0, cXb = 1023, cYb = 1023;   // raw values at the top-left and bottom-right crosshairs
#define CAL_MAGIC 0xED6E
#define CAL_ADDR 0        // 10 bytes, unchanged since v1
#define LVL_ADDR 10       // magic byte, level byte. An EEPROM written by v1 has neither: Normal is used.
#define LVL_MAGIC 0x7A

// Pressure p = 1023 - (z2 - z1): 0 when nothing touches, higher when pressed harder.
// A touch STARTS above the first value and is KEPT above the second one (hysteresis). Low, Normal, High sensitivity.
const uint8_t P_START[] = {150, 80, 45};
const uint8_t P_KEEP[] = {85, 45, 25};
#define SPREAD_MAX 20     // raw units: the middle three of five readings must agree this well
#define RELEASE_MS 100
#define DRAG_PX 12

MCUFRIEND_kbv tft;
uint8_t level = 1;

#define RGB(r, g, b) ((uint16_t)(((uint16_t)((r) & 0xF8) << 8) | ((uint16_t)((g) & 0xFC) << 3) | ((b) >> 3)))
#define C_BG    RGB(14, 16, 20)
#define C_PANEL RGB(30, 33, 40)
#define C_OFF   RGB(46, 50, 60)
#define C_OFFL  RGB(26, 28, 33)
#define C_ON    RGB(22, 128, 74)
#define C_ACC   RGB(52, 100, 214)
#define C_PRESS RGB(96, 136, 232)
#define C_TEXT  0xFFFF
#define C_DIM   RGB(150, 156, 170)
#define C_WARN  RGB(236, 170, 40)
#define C_BAD   RGB(214, 64, 64)
#define C_OK    RGB(70, 200, 120)

// ---- state (kept small: the Uno has 2 KB of RAM). Only the visible window of each list is held. ----
#define WIN 6
#define AROWS 5
#define NAMELEN 11
#define ATEXT 38
struct Dev { char name[NAMELEN + 1]; char t, s, r; char v[7]; };
struct ARow { char k, c; char text[ATEXT + 1]; };
Dev dev[WIN];
char scn[WIN][NAMELEN + 1];
ARow ar[AROWS];
uint8_t nDev = 0, nScn = 0, dOff = 0, sOff = 0;
bool dWait = false, sWait = false;                   // scrolled: ignore rows until the Pi names the new window
uint8_t aList = 0, aTotal = 0, aOff = 0, aGen = 0, pins = 0;
char aTitle[20];                                     // keypad message or list title
uint8_t gen = 0;
uint8_t sLLM = 2, sVLM = 2, sSTT = 2, sPend = 0, sLive = 1;     // 0 down, 1 ok, 2 unknown
char clk[6] = "--:--";
char toast[17];
uint32_t toastUntil = 0;
uint32_t lastRx = 0, lastHb = 0, lastChk = 0, testUntil = 0, lastKey = 0, probeAt = 0;
uint16_t probeId = 0;
bool probeDrawn = false;
bool linkOk = false;

enum { SC_DEV, SC_SCN, SC_SYS, SC_ADM, SC_TEST };
uint8_t screen = SC_DEV;
bool dAll = true, dHdr = false, dNav = false, dBody = false, dBar = false, dTop = false;
uint8_t dCells = 0;                                  // tiles, scene buttons or admin rows to redraw
// what to ask the Pi for once the screen is drawn (it does not read serial while it draws)
#define Q_LEFT 1
#define Q_OPEN 2
#define Q_DEV 4
#define Q_SCN 8
#define Q_ADM 16
uint8_t ask = 0;

// ---- strings kept in flash ----
const char T_NAMES[] PROGMEM = "LIGHT\0OUTLET\0FAN\0COVER\0SENSOR\0LOCK\0DEVICE";
const char T_LETTERS[] PROGMEM = "LOFCSK";
const char S_ON[] PROGMEM = "ON";
const char S_OFF[] PROGMEM = "OFF";
const char S_OFFL[] PROGMEM = "OFFLINE";
const char N_TABS[] PROGMEM = "Home\0\0\0Scenes\0System\0Admin";    // 7 bytes each
const char KEYS[] PROGMEM = "123456789<0>";

// ---- drawing helpers ----
void txt(int16_t x, int16_t y, uint8_t sz, uint16_t fg, const char* s) {
  tft.setTextSize(sz);
  tft.setTextColor(fg);
  tft.setCursor(x, y);
  tft.print(s);
}
void txtP(int16_t x, int16_t y, uint8_t sz, uint16_t fg, const char* s) {
  tft.setTextSize(sz);
  tft.setTextColor(fg);
  tft.setCursor(x, y);
  tft.print((const __FlashStringHelper*)s);
}
void ctxt(int16_t x, int16_t y, int16_t w, int16_t h, uint8_t sz, uint16_t fg, const char* s) {
  txt(x + (w - (int16_t)strlen(s) * 6 * sz) / 2, y + (h - 8 * sz) / 2, sz, fg, s);
}
void ctxtP(int16_t x, int16_t y, int16_t w, int16_t h, uint8_t sz, uint16_t fg, const char* s) {
  txtP(x + (w - (int16_t)strlen_P(s) * 6 * sz) / 2, y + (h - 8 * sz) / 2, sz, fg, s);
}
#define TXF(x, y, sz, fg, str) txtP(x, y, sz, fg, PSTR(str))
#define CTF(x, y, w, h, sz, fg, str) ctxtP(x, y, w, h, sz, fg, PSTR(str))
void button(int16_t x, int16_t y, int16_t w, int16_t h, uint16_t fill, uint8_t sz, const char* label) {
  tft.fillRoundRect(x, y, w, h, 6, fill);
  ctxtP(x, y, w, h, sz, C_TEXT, label);
}

void toastP(const __FlashStringHelper* s) {
  strncpy_P(toast, (const char*)s, 16);
  toast[16] = 0;
  toastUntil = millis() + 2500UL;
  if (!toastUntil) toastUntil = 1;
  dHdr = true;
}
void toastS(const char* s) {
  strncpy(toast, s, 16);
  toast[16] = 0;
  toastUntil = millis() + 2500UL;
  if (!toastUntil) toastUntil = 1;
  dHdr = true;
}

void drawHeader() {
  tft.fillRect(0, 0, 320, 24, C_PANEL);
  if (toastUntil) txt(6, 4, 2, C_WARN, toast);
  else TXF(6, 4, 2, C_TEXT, "Edge Home");
  tft.fillCircle(214, 12, 5, linkOk ? C_OK : C_BAD);
  txt(232, 4, 2, C_DIM, clk);
}

void drawLock(int16_t x, int16_t y, bool open) {          // padlock, 10 x 14
  tft.drawRect(x + (open ? 5 : 2), y, 6, 8, C_TEXT);
  tft.fillRect(x, y + 6, 10, 8, open ? C_OK : C_WARN);
}

void drawNav() {
  for (uint8_t t = 0; t < 4; t++) {
    int16_t x = t * 80;
    uint16_t fill = t == screen ? C_ACC : C_PANEL;
    tft.fillRect(x, 204, 80, 36, fill);
    tft.drawFastVLine(x, 204, 36, C_BG);
    ctxtP(t == 3 ? x - 6 : x, 204, 80, 36, 2, C_TEXT, N_TABS + t * 7);
    if (t == 3) drawLock(x + 68, 214, screen == SC_ADM && aList);
  }
}

// ---- grids ----
void drawCellBg(uint8_t slot, uint16_t fill) {
  tft.fillRoundRect(5 + (slot % 3) * 105, 28 + (slot / 3) * 88, 100, 82, 8, fill);
}

void drawTile(uint8_t slot, bool pressed) {
  int16_t x = 5 + (slot % 3) * 105, y = 28 + (slot / 3) * 88;
  if (dOff + slot >= nDev) { tft.fillRect(x, y, 100, 82, C_BG); return; }
  Dev& d = dev[slot];
  if (!d.name[0]) { drawCellBg(slot, C_OFFL); return; }              // not here yet
  bool known = (d.s == '0' || d.s == '1');
  drawCellBg(slot, pressed ? C_PRESS : d.s == '1' ? C_ON : (d.s == '0' ? C_OFF : C_OFFL));
  const char* type = T_NAMES;
  for (uint8_t i = 0; i < 6 && pgm_read_byte(T_LETTERS + i) != d.t; i++) type += strlen_P(type) + 1;
  txtP(x + 8, y + 8, 1, known ? C_TEXT : C_DIM, type);
  if (d.r == '1') TXF(x + 66, y + 8, 1, C_WARN, "HOLD");
  char nm[9];
  strncpy(nm, d.name, 8);
  nm[8] = 0;
  txt(x + 8, y + 26, 2, known ? C_TEXT : C_DIM, nm);
  if (!known) txtP(x + 8, y + 54, 2, C_DIM, S_OFFL);
  else if (d.v[0]) txt(x + 8, y + 54, 2, C_TEXT, d.v);
  else txtP(x + 8, y + 54, 2, C_TEXT, d.s == '1' ? S_ON : S_OFF);
}

void drawSceneBtn(uint8_t slot, bool pressed) {
  int16_t x = 5 + (slot % 3) * 105, y = 28 + (slot / 3) * 88;
  if (sOff + slot >= nScn) { tft.fillRect(x, y, 100, 82, C_BG); return; }
  drawCellBg(slot, pressed ? C_PRESS : C_ACC);
  char nm[9];
  strncpy(nm, scn[slot], 8);
  nm[8] = 0;
  ctxt(x, y, 100, 82, 2, C_TEXT, nm);
}

// ---- admin ----
bool smallKind(char k) { return k == 's' || k == 't' || k == 'h'; }
bool holdKind(char k) { return k == 'H' || k == 'h' || k == 'B'; }
uint16_t colorOf(char c) { return c == 'g' ? C_OK : c == 'r' ? C_BAD : c == 'o' ? C_WARN : c == 'd' ? C_DIM : C_TEXT; }

void drawRow(uint8_t i, bool pressed) {
  ARow& a = ar[i];
  int16_t y = 52 + i * 30;
  if (a.k == 'B') {                                            // the big switch covers the row below
    button(4, y, 308, 58, pressed ? C_PRESS : a.c == 'g' ? C_ON : C_BAD, 2, PSTR(""));
    ctxt(4, y, 308, 58, 2, C_TEXT, a.text);
    return;
  }
  bool empty = !a.k || a.k == '_';
  if (empty && i && ar[i - 1].k == 'B') return;
  tft.fillRect(0, y, 315, 30, C_BG);
  if (empty) return;
  if (a.k != '.' && a.k != 's') tft.fillRoundRect(4, y, 308, 28, 4, pressed ? C_PRESS : C_OFF);
  if (holdKind(a.k)) tft.fillRect(4, y + 2, 4, 24, C_WARN);
  bool small = smallKind(a.k);
  txt(12, y + (small ? 10 : 6), small ? 1 : 2, colorOf(a.c), a.text);
}

void drawKey(uint8_t i) {
  char k[3] = { (char)pgm_read_byte(KEYS + i), 0, 0 };
  if (k[0] == '>') { k[0] = 'O'; k[1] = 'K'; }
  int16_t x = 5 + (i % 3) * 105, y = 48 + (i / 3) * 39;
  button(x, y, 100, 36, C_OFF, 2, PSTR(""));
  ctxt(x, y, 100, 36, 2, C_TEXT, k);
}

void drawPinTop() {                                            // message and one star per key, never the digits
  tft.fillRect(0, 26, 320, 20, C_BG);
  txt(5, 28, 2, C_TEXT, aTitle);
  for (uint8_t i = 0; i < pins; i++) txtP(222 + i * 12, 28, 2, C_WARN, PSTR("*"));
}

void drawTitle() {
  tft.fillRect(0, 26, 320, 24, C_BG);
  button(2, 27, 64, 22, C_OFF, 1, PSTR("< Back"));
  button(254, 27, 64, 22, C_OFF, 1, PSTR("Lock"));
  ctxt(66, 26, 188, 24, 2, C_TEXT, aTitle);
}

void drawBar() {                                              // thin scroll bar, only when there is more
  uint8_t total = 0, off = 0, vis = 2;
  if (screen == SC_DEV) { total = (nDev + 2) / 3; off = dOff / 3; }
  else if (screen == SC_SCN) { total = (nScn + 2) / 3; off = sOff / 3; }
  else if (screen == SC_ADM && aList) { total = aTotal; off = aOff; vis = AROWS; }
  int16_t top = screen == SC_ADM ? 52 : 28, h = 202 - top;
  tft.fillRect(316, top, 4, h, C_BG);
  if (total <= vis) return;
  tft.fillRect(317, top, 3, h, C_OFF);
  tft.fillRect(317, top + (int16_t)((int32_t)h * off / total), 3, (int16_t)((int32_t)h * vis / total), C_DIM);
}

// ---- system ----
const char L_ROWS[] PROGMEM = "Brain (LLM)\0\0\0Vision (VLM)\0\0Speech (STT)\0\0Pending nodes\0Updates\0\0\0\0\0\0\0Pi link";   // 14 each
const char V_OK[] PROGMEM = "OK";
const char V_DOWN[] PROGMEM = "DOWN";
const char V_UNK[] PROGMEM = "--";
const char V_LOST[] PROGMEM = "LOST";
const char V_LIVE[] PROGMEM = "LIVE";
const char V_POLL[] PROGMEM = "POLL 2s";
const char* const LEVELS[] = {"Touch: Low", "Touch: Normal", "Touch: High"};

void sysRow(uint8_t i, uint16_t col, const char* textP) {
  int16_t y = 28 + i * 23;
  txtP(12, y + 2, 2, C_TEXT, L_ROWS + i * 14);
  tft.fillRoundRect(216, y, 96, 20, 5, col);
  ctxtP(216, y, 96, 20, 2, col == C_OK || col == C_WARN ? C_BG : C_TEXT, textP);
}
void sysStatus(uint8_t i, uint8_t v) {
  sysRow(i, v == 1 ? C_OK : (v == 0 ? C_BAD : C_OFF), v == 1 ? V_OK : (v == 0 ? V_DOWN : V_UNK));
}
void drawSys() {
  sysStatus(0, sLLM);
  sysStatus(1, sVLM);
  sysStatus(2, sSTT);
  char b[4];
  utoa(sPend, b, 10);
  sysRow(3, sPend ? C_WARN : C_OK, PSTR(""));
  ctxt(216, 97, 96, 20, 2, C_BG, b);
  sysRow(4, !linkOk ? C_OFF : sLive ? C_OK : C_WARN, !linkOk ? V_UNK : sLive ? V_LIVE : V_POLL);
  sysRow(5, linkOk ? C_OK : C_BAD, linkOk ? V_OK : V_LOST);
  button(4, 172, 96, 28, C_OFF, 1, PSTR(""));
  ctxt(4, 172, 96, 28, 1, C_TEXT, LEVELS[level]);
  button(104, 172, 112, 28, C_OFF, 2, PSTR("Calibrate"));
  button(220, 172, 96, 28, C_OFF, 2, PSTR("Test"));
}

void drain();

void drawCell(uint8_t s) {
  if (screen == SC_DEV) { drawTile(s, false); probeDrawn = true; }
  else if (screen == SC_SCN) drawSceneBtn(s, false);
  else if (screen == SC_ADM && aList && s < AROWS) drawRow(s, false);
}

void drawBody() {
  tft.fillRect(0, 26, 320, 178, C_BG);
  drain();
  if (screen == SC_SYS) { drawSys(); return; }
  if (screen == SC_ADM && !aList) {
    drawPinTop();
    for (uint8_t i = 0; i < 12; i++) { drawKey(i); drain(); }
    return;
  }
  if (screen == SC_DEV && !nDev) {
    if (linkOk) CTF(0, 100, 320, 16, 2, C_DIM, "No devices");
    else CTF(0, 100, 320, 16, 2, C_DIM, "Waiting for Pi...");
  } else if (screen == SC_SCN && !nScn) {
    CTF(0, 100, 320, 16, 2, C_DIM, "No scenes");
  } else {
    if (screen == SC_ADM) drawTitle();
    for (uint8_t s = 0; s < WIN; s++) { drawCell(s); drain(); }
  }
  drawBar();
}

// Each flag is cleared before drawing, so a line read meanwhile can set it again.
void redraw() {
  if (dAll) { dAll = false; tft.fillScreen(C_BG); dHdr = dNav = dBody = true; drain(); }
  if (dHdr) { dHdr = false; drawHeader(); drain(); }
  if (dNav) { dNav = false; drawNav(); drain(); }
  if (dBody) { dBody = false; dCells = 0; dBar = dTop = false; drawBody(); return; }
  if (dTop) { dTop = false; if (aList) drawTitle(); else drawPinTop(); drain(); }
  for (uint8_t s = 0; s < WIN; s++)
    if (dCells & (1 << s)) { dCells &= ~(1 << s); drawCell(s); drain(); }
  if (dBar) { dBar = false; drawBar(); }
}

// ---- touch (resistive: it reads where the two foils press together, so it needs some force) ----
struct { int16_t x, y, z; } rawP;
int16_t tx = 0, ty = 0;

// median of five; -1 if the middle three disagree (noise, or the finger coming or going)
int16_t median5(uint8_t pin) {
  int16_t a[5];
  for (uint8_t i = 0; i < 5; i++) {
    int16_t v = analogRead(pin);
    uint8_t j = i;
    while (j && a[j - 1] > v) { a[j] = a[j - 1]; j--; }
    a[j] = v;
  }
  return a[3] - a[1] > SPREAD_MAX ? -1 : a[2];
}
int16_t pressure() {
  pinMode(XP, OUTPUT); digitalWrite(XP, LOW);
  pinMode(YM, OUTPUT); digitalWrite(YM, HIGH);
  pinMode(XM, INPUT); pinMode(YP, INPUT);            // pinMode INPUT also turns the pull-up off
  int16_t z1 = analogRead(XM), z2 = analogRead(YP);
  return 1023 - (z2 - z1);
}
// Same pin sequence and sense as the Adafruit TouchScreen library used by v1, so a stored calibration still fits.
bool sample(uint8_t need) {
  int16_t z = pressure(), x = -1, y = -1;
  if (z >= need) {
    pinMode(YM, INPUT);                              // YP is already an input
    pinMode(XP, OUTPUT); digitalWrite(XP, HIGH);
    pinMode(XM, OUTPUT); digitalWrite(XM, LOW);
    x = median5(YP);
    pinMode(XP, INPUT); pinMode(XM, INPUT);
    pinMode(YM, OUTPUT); digitalWrite(YM, LOW);
    pinMode(YP, OUTPUT); digitalWrite(YP, HIGH);
    y = median5(XM);
    z = min(z, pressure());                          // still down after reading the position
    if (x >= 0) x = 1023 - x;
    if (y >= 0) y = 1023 - y;
  }
  pinMode(XP, OUTPUT); pinMode(XM, OUTPUT);          // give the shared pins back to the LCD
  pinMode(YP, OUTPUT); pinMode(YM, OUTPUT);
  rawP.x = x; rawP.y = y; rawP.z = z;
  return z >= need && x > 20 && x < 1000 && y > 20 && y < 1000;
}

bool readTouch(bool down) {
  if (!sample(down ? P_KEEP[level] : P_START[level])) return false;
  tx = constrain(map(rawP.y, cYa, cYb, 8, 311), 0, 319);   // rotation 1 (landscape)
  ty = constrain(map(rawP.x, cXa, cXb, 8, 231), 0, 239);
  return true;
}

bool loadCal() {
  uint16_t m; EEPROM.get(CAL_ADDR, m);
  if (m != CAL_MAGIC) return false;
  EEPROM.get(CAL_ADDR + 2, cXa); EEPROM.get(CAL_ADDR + 4, cYa);
  EEPROM.get(CAL_ADDR + 6, cXb); EEPROM.get(CAL_ADDR + 8, cYb);
  return abs(cXa - cXb) > 150 && abs(cYa - cYb) > 150;
}
void saveCal() {
  uint16_t m = CAL_MAGIC;
  EEPROM.put(CAL_ADDR, m);
  EEPROM.put(CAL_ADDR + 2, cXa); EEPROM.put(CAL_ADDR + 4, cYa);
  EEPROM.put(CAL_ADDR + 6, cXb); EEPROM.put(CAL_ADDR + 8, cYb);
}
void loadLevel() {
  if (EEPROM.read(LVL_ADDR) == LVL_MAGIC && EEPROM.read(LVL_ADDR + 1) < 3) level = EEPROM.read(LVL_ADDR + 1);
}
void saveLevel() {
  EEPROM.update(LVL_ADDR, LVL_MAGIC);
  EEPROM.update(LVL_ADDR + 1, level);
}

void crosshair(int16_t x, int16_t y) {
  tft.fillScreen(C_BG);
  tft.drawFastHLine(x - 10, y, 21, C_TEXT);
  tft.drawFastVLine(x, y - 10, 21, C_TEXT);
  tft.drawCircle(x, y, 6, C_WARN);
  CTF(0, 100, 320, 16, 2, C_TEXT, "Press the cross");
  CTF(0, 124, 320, 8, 1, C_DIM, "hold the fingertip still");
}
void waitRelease() {
  uint32_t quiet = millis();
  while (millis() - quiet < 300) if (sample(P_KEEP[level])) quiet = millis();
}
bool calPoint(int16_t cx, int16_t cy, int16_t& ox, int16_t& oy) {
  crosshair(cx, cy);
  waitRelease();
  long sx = 0, sy = 0; uint8_t n = 0; uint32_t t0 = millis();
  while (n < 12) {
    if ((int32_t)(millis() - t0) > 20000L) return false;
    if (sample(P_START[level])) { sx += rawP.x; sy += rawP.y; n++; delay(15); }
  }
  ox = sx / n; oy = sy / n;
  waitRelease();
  return true;
}
bool runCal() {
  int16_t xa, ya, xb, yb;
  if (!calPoint(8, 8, xa, ya)) return false;
  if (!calPoint(311, 231, xb, yb)) return false;
  if (abs(xa - xb) < 150 || abs(ya - yb) < 150) return false;   // the two points were not far enough apart
  cXa = xa; cYa = ya; cXb = xb; cYb = yb;
  saveCal();
  Serial.print(F("CAL ")); Serial.print(xa); Serial.print(' '); Serial.print(ya); Serial.print(' ');
  Serial.print(xb); Serial.print(' '); Serial.println(yb);
  return true;
}

// ---- what is under the finger ----
#define ID_NONE 255
#define ID_CELL 10
#define ID_LEVEL 20
#define ID_SYSCAL 21
#define ID_SYSTEST 22
#define ID_TESTEXIT 23
#define ID_TESTCLR 24
#define ID_BACK 25
#define ID_LOCK 26
#define ID_KEY 30

bool isCell(uint8_t id) { return id >= ID_CELL && id < ID_CELL + WIN; }

uint8_t gridSlot(int16_t x, int16_t y) {
  if (x < 5 || y < 28) return 255;
  uint8_t col = (x - 5) / 105, row = (y - 28) / 88;
  if (col > 2 || row > 1) return 255;
  if ((x - 5) % 105 >= 100 || (y - 28) % 88 >= 82) return 255;
  return row * 3 + col;
}

uint8_t hit(int16_t x, int16_t y) {
  if (screen == SC_TEST) {
    if (y < 26 && x >= 240) return ID_TESTEXIT;
    if (y >= 212 && x < 110) return ID_TESTCLR;
    return ID_NONE;
  }
  if (y >= 204) return min(x / 80, 3);                        // tabs: ids 0..3
  if (screen == SC_DEV || screen == SC_SCN) {
    uint8_t s = gridSlot(x, y);
    if (s == 255) return ID_NONE;
    if (screen == SC_DEV ? (dOff + s < nDev && dev[s].name[0]) : (sOff + s < nScn && scn[s][0])) return ID_CELL + s;
  } else if (screen == SC_SYS) {
    if (y >= 172 && y < 202) return x < 102 ? ID_LEVEL : x < 218 ? ID_SYSCAL : ID_SYSTEST;
  } else if (!aList) {                                        // keypad
    if (y >= 48 && x >= 5) {
      uint8_t col = (x - 5) / 105, row = (y - 48) / 39;
      if (col < 3 && row < 4) return ID_KEY + row * 3 + col;
    }
  } else {
    if (y >= 26 && y < 52) return x < 72 ? ID_BACK : x > 248 ? ID_LOCK : ID_NONE;
    if (y >= 52) {
      uint8_t s = (y - 52) / 30;
      if (s >= AROWS) return ID_NONE;
      if ((!ar[s].k || ar[s].k == '_') && s && ar[s - 1].k == 'B') s--;
      if (ar[s].k && ar[s].k != '_') return ID_CELL + s;
    }
  }
  return ID_NONE;
}

bool isHold(uint8_t id) {
  if (!isCell(id)) return false;
  if (screen == SC_DEV) return dev[id - ID_CELL].r == '1';
  return screen == SC_ADM && holdKind(ar[id - ID_CELL].k);
}

bool needLink() {
  if (!linkOk) toastP(F("No link"));
  return linkOk;
}

void sendTwo(char cmd, char what, uint8_t a, int16_t b) {      // "<cmd> <what> <a> [b]"
  Serial.print(cmd); Serial.print(' ');
  if (what) { Serial.print(what); Serial.print(' '); }
  Serial.print(a);
  if (b >= 0) { Serial.print(' '); Serial.print(b); }
  Serial.println();
}

// `g` is the generation that was on the screen when the finger went down
void act(uint8_t id, uint8_t g, bool held) {
  uint8_t s = id - ID_CELL;
  if (!needLink()) return;
  if (screen == SC_ADM) { sendTwo(held ? 'H' : 'R', 0, s, g); return; }
  bool scene = screen == SC_SCN;
  sendTwo('A', scene ? 'S' : 'T', (scene ? sOff : dOff) + s, g);
  toastP(scene ? F("Running scene") : F("Sending..."));
}

void drawTestHdr() {
  tft.fillRect(0, 0, 320, 24, C_PANEL);
  TXF(6, 4, 2, C_TEXT, "Touch test");
  button(250, 2, 64, 20, C_BAD, 2, PSTR("EXIT"));
}
void drawTestBody() {
  tft.fillRect(0, 26, 320, 214, C_BG);
  TXF(8, 30, 1, C_DIM, "Touch anywhere. p = pressure, start/keep at");
  char b[12];
  utoa(P_START[level], b, 10);
  strcat_P(b, PSTR("/"));
  utoa(P_KEEP[level], b + strlen(b), 10);
  txt(272, 30, 1, C_DIM, b);
  button(4, 212, 100, 24, C_OFF, 2, PSTR("CLEAR"));
}
void startTest() {
  screen = SC_TEST;
  testUntil = millis() + 90000UL;
  tft.fillScreen(C_BG);
  drawTestHdr();
  drawTestBody();
}
char* put(char* p, int16_t v) {                      // " <v>"
  *p++ = ' ';
  itoa(v, p, 10);
  return p + strlen(p);
}
void testTick(bool pressed) {
  static uint32_t last = 0;
  uint32_t now = millis();
  if ((int32_t)(now - testUntil) >= 0) { screen = SC_SYS; dAll = true; return; }
  if (!pressed || now - last < 80) return;
  last = now;
  char b[24];
  strcpy_P(b, PSTR("RAW"));
  put(put(put(b + 3, rawP.x), rawP.y), rawP.z);
  tft.fillRect(8, 44, 240, 40, C_BG);
  txt(8, 44, 2, C_TEXT, b);
  Serial.print(F("TST ")); Serial.print(b + 4);
  strcpy_P(b, PSTR("MAP"));
  put(put(b + 3, tx), ty);
  txt(8, 66, 2, C_OK, b);
  Serial.println(b + 3);                              // "TST x y p mx my"
  if (ty > 26) tft.fillCircle(tx, ty, 3, C_WARN);
}

void goScreen(uint8_t s) {
  if (screen == SC_ADM) ask |= Q_LEFT;
  screen = s;
  aList = 0;
  if (s == SC_ADM) {
    pins = 0;
    strcpy_P(aTitle, PSTR("Wait..."));
    ask |= Q_OPEN;
  }
  dAll = true;
}

void key(uint8_t i) {
  if (!needLink()) return;
  char k = pgm_read_byte(KEYS + i);
  Serial.print(F("K "));
  Serial.println(k);
  lastKey = millis();
  if (k == '>') pins = 0;
  else if (k == '<') { if (pins) pins--; }
  else if (pins < 8) pins++;
  dTop = true;
}

void onTap(uint8_t id, uint8_t g) {
  if (id <= 3) { if (id != screen) goScreen(id); }
  else if (isCell(id)) act(id, g, false);
  else if (id == ID_LEVEL) { level = (level + 1) % 3; saveLevel(); sendTwo('T', 'L', level, -1); dBody = true; }
  else if (id == ID_SYSTEST) startTest();
  else if (id == ID_SYSCAL) { runCal(); dAll = true; }
  else if (id == ID_TESTEXIT) { screen = SC_SYS; dAll = true; }
  else if (id == ID_TESTCLR) drawTestBody();
  else if (id == ID_BACK || id == ID_LOCK) Serial.println(id == ID_BACK ? 'G' : 'Q');
  else if (id >= ID_KEY && id < ID_KEY + 12) key(id - ID_KEY);
}

void highlight(uint8_t id, bool on) {
  if (!isCell(id)) return;
  uint8_t s = id - ID_CELL;
  if (screen == SC_DEV) drawTile(s, on);
  else if (screen == SC_SCN) drawSceneBtn(s, on);
  else if (screen == SC_ADM && aList) drawRow(s, on);
}

bool scrollable() {
  return (screen == SC_DEV && nDev > WIN) || (screen == SC_SCN && nScn > WIN) ||
         (screen == SC_ADM && aList && aTotal > AROWS);
}

// move the rows of a window by `by` items and blank what comes into view
void shift(void* rows, uint8_t size, int8_t by) {
  uint8_t* p = (uint8_t*)rows;
  uint8_t n = abs(by) < WIN ? WIN - abs(by) : 0;
  if (by > 0) { memmove(p, p + by * size, n * size); memset(p + n * size, 0, (WIN - n) * size); }
  else { memmove(p - by * size, p, n * size); memset(p, 0, (WIN - n) * size); }
}

void scroll(int16_t dy) {
  int16_t step = abs(dy) > 100 ? 6 : 3;              // a long swipe moves two rows
  if (dy > 0) step = -step;                          // finger down: back towards the start
  if (screen == SC_ADM) {
    uint8_t to = constrain((int16_t)aOff + step, 0, aTotal - AROWS);
    if (to == aOff) return;
    aOff = to;
    ask |= Q_ADM;
  } else {
    bool d = screen == SC_DEV;
    uint8_t& off = d ? dOff : sOff;
    uint8_t n = d ? nDev : nScn;
    uint8_t to = constrain((int16_t)off + step, 0, (n + 2) / 3 * 3 - WIN);
    if (to == off) return;
    if (d) { shift(dev, sizeof(Dev), to - off); dWait = true; ask |= Q_DEV; }
    else { shift(scn, sizeof scn[0], to - off); sWait = true; ask |= Q_SCN; }
    off = to;
    dCells = 0x3F;
  }
  dBar = true;
}

uint8_t downId = ID_NONE, downGen = 0, pc = 0, dragN = 0;
bool isDown = false, held = false, drag = false;
int16_t px = 0, py = 0, y0 = 0;
uint32_t downAt = 0, lastSeen = 0;

void pollTouch() {
  bool press = readTouch(isDown);
  uint32_t now = millis();
  if (screen == SC_TEST) testTick(press);
  if (press) {
    lastSeen = now;
    if (!isDown) {
      if (++pc < 2) return;                           // two readings in a row: a few ms, not a spike
      isDown = true; downId = hit(tx, ty); downAt = now; held = drag = false; dragN = 0;
      downGen = screen == SC_ADM ? aGen : gen;
      px = tx; py = y0 = ty;
      highlight(downId, true);
      if (isHold(downId)) toastP(F("Hold to confirm"));
      return;
    }
    px = tx; py = ty;
    if (!drag && !held && scrollable()) {
      if (abs(py - y0) < DRAG_PX) dragN = 0;
      else if (++dragN >= 2) { drag = true; highlight(downId, false); }
    }
    if (!drag && !held && isHold(downId) && now - downAt >= 1000UL && hit(px, py) == downId) { held = true; act(downId, downGen, true); }
  } else if (!isDown) {
    pc = 0;
  } else if (now - lastSeen > RELEASE_MS) {
    isDown = false; pc = 0;
    if (drag) { scroll(py - y0); return; }
    highlight(downId, false);
    if (!held && downId != ID_NONE && hit(px, py) == downId) {
      if (isHold(downId)) toastP(F("Hold to confirm"));
      else onTap(downId, downGen);
    }
  }
}

// ---- serial protocol ----
#define LINEMAX 48
char lineBuf[LINEMAX];
uint8_t lineLen = 0;
#define IS(x) (!strcmp_P(cmd, PSTR(x)))

int16_t argN() { char* t = strtok(NULL, " "); return t ? atoi(t) : 0; }

void copyText(char* to, const char* from, uint8_t n) {
  memset(to, 0, n + 1);
  if (from) strncpy(to, from, n);
}

void window_(uint8_t n, uint8_t off, uint8_t& nWas, uint8_t& offWas, void* rows, uint8_t size, uint8_t scr, bool& wait) {
  wait = false;
  if (off != offWas) { memset(rows, 0, WIN * size); offWas = off; nWas = ~n; }
  if (n == nWas) return;
  if ((n == 0) != (nWas == 0) && screen == scr) dBody = true;
  nWas = n;
  for (uint8_t s = 0; s < WIN; s++) if (off + s >= n) memset((uint8_t*)rows + s * size, 0, size);
  if (screen == scr) { dCells = 0x3F; dBar = true; }
}

void handle(char* s) {
  char* cmd = strtok(s, " ");
  if (!cmd) return;
  lastRx = millis();
  if (!lastRx) lastRx = 1;
  if (IS("PING")) {
    uint16_t n = argN();
    if (n) { probeId = n; probeAt = millis(); probeDrawn = false; }
    else Serial.println(F("PONG"));
  } else if (IS("T")) {
    char* a = strtok(NULL, " ");
    if (a && strlen(a) == 5 && strcmp(a, clk)) { strcpy(clk, a); dHdr = true; }
  } else if (IS("DN")) {
    uint8_t n = argN();
    gen = argN();
    window_(n, argN(), nDev, dOff, dev, sizeof(Dev), SC_DEV, dWait);
  } else if (IS("SN")) {
    uint8_t n = argN();
    window_(n, argN(), nScn, sOff, scn, sizeof scn[0], SC_SCN, sWait);
  } else if (IS("D")) {
    uint8_t i = argN();
    char* t = strtok(NULL, " ");
    char* st = strtok(NULL, " ");
    char* r = strtok(NULL, " ");
    char* nm = strtok(NULL, "");
    if (dWait || i >= WIN || !t || !st || !r) return;
    Dev n;
    copyText(n.name, nm, NAMELEN);
    n.t = t[0]; n.s = st[0]; n.r = r[0];
    memcpy(n.v, dev[i].v, sizeof n.v);
    if (memcmp(&n, &dev[i], sizeof n)) { dev[i] = n; if (screen == SC_DEV) dCells |= 1 << i; }
  } else if (IS("V")) {
    uint8_t i = argN();
    char* v = strtok(NULL, " ");
    if (dWait || i >= WIN) return;
    char nv[7];
    copyText(nv, v, 6);
    if (memcmp(nv, dev[i].v, sizeof nv)) { memcpy(dev[i].v, nv, sizeof nv); if (screen == SC_DEV) dCells |= 1 << i; }
  } else if (IS("S")) {
    uint8_t i = argN();
    char* nm = strtok(NULL, "");
    if (sWait || i >= WIN || !nm) return;
    if (strncmp(scn[i], nm, NAMELEN)) { copyText(scn[i], nm, NAMELEN); if (screen == SC_SCN) dCells |= 1 << i; }
  } else if (IS("Y")) {
    uint8_t a = argN(), b = argN(), c = argN(), d = argN(), u = argN();
    if (a != sLLM || b != sVLM || c != sSTT || d != sPend || u != sLive) {
      sLLM = a; sVLM = b; sSTT = c; sPend = d; sLive = u;
      if (screen == SC_SYS) dBody = true;
    }
  } else if (IS("TOAST")) {
    char* m = strtok(NULL, "");
    if (m) toastS(m);
  } else if (screen != SC_ADM) {
    return;
  } else if (IS("AK")) {
    char* m = strtok(NULL, "");
    if (aList) { aList = 0; pins = 0; dBody = dNav = true; }
    if (m && strncmp(aTitle, m, sizeof aTitle - 1)) { copyText(aTitle, m, sizeof aTitle - 1); dTop = true; }
  } else if (IS("AS")) {
    uint8_t n = argN(), off = argN();
    aGen = argN();
    char* m = strtok(NULL, "");
    if (!aList) { aList = 1; aTitle[0] = 0; memset(ar, 0, sizeof ar); dBody = dNav = true; }
    if (n != aTotal || off != aOff) { aTotal = n; aOff = off; dBar = true; }
    if (m && strncmp(aTitle, m, sizeof aTitle - 1)) { copyText(aTitle, m, sizeof aTitle - 1); dTop = true; }
  } else if (IS("AR") && aList) {
    uint8_t i = argN();
    char* kc = strtok(NULL, " ");
    char* m = strtok(NULL, "");
    if (i >= AROWS || !kc || !kc[1]) return;
    ARow n;
    n.k = kc[0]; n.c = kc[1];
    copyText(n.text, m, ATEXT);
    if (memcmp(&n, &ar[i], sizeof n)) {
      if (ar[i].k == 'B' && n.k != 'B' && i + 1 < AROWS) dCells |= 1 << (i + 1);
      ar[i] = n;
      dCells |= 1 << i;
    }
  }
}

void feed(uint8_t c) {
  if (c == '\r') return;
  if (c == '\n') {
    lineBuf[lineLen] = 0;
    lineLen = 0;
    handle(lineBuf);
  } else if (lineLen < LINEMAX - 1) {
    lineBuf[lineLen++] = c;
  }
}
void drain() { while (Serial.available()) feed(Serial.read()); }

// ---- after drawing: what we want from the Pi, and the latency probe ----
void after() {
  if (ask) {
    if (ask & Q_LEFT) Serial.println('X');
    if (ask & Q_OPEN) Serial.println('N');
    if (ask & Q_DEV) sendTwo('W', 'D', dOff, -1);
    if (ask & Q_SCN) sendTwo('W', 'S', sOff, -1);
    if (ask & Q_ADM) sendTwo('W', 'A', aOff, -1);
    ask = 0;
  }
  if (probeId && !dCells && (probeDrawn || millis() - probeAt > 400UL)) {
    Serial.print(F("PONG ")); Serial.print(probeId); Serial.print(' '); Serial.println(probeDrawn ? 1 : 0);
    probeId = 0;
  }
}

// ---- housekeeping: link supervision, toast expiry, heartbeat ----
void hello() {
  Serial.println(F("HELLO panel1 v2"));
  Serial.println(F("SYNC"));
}
void tick() {
  uint32_t now = millis();
  if (now - lastChk < 500UL) return;
  lastChk = now;
  bool ok = lastRx && (now - lastRx < 15000UL);
  if (ok != linkOk) {
    linkOk = ok;
    dHdr = true;
    if (screen == SC_SYS) dBody = true;
    if (!ok) {                                   // never show a stale value: everything becomes unknown
      for (uint8_t i = 0; i < WIN; i++) { dev[i].s = 'u'; dev[i].v[0] = 0; }
      sLLM = sVLM = sSTT = 2;
      aList = 0; pins = 0;
      strcpy_P(aTitle, PSTR("No link"));
      dBody = dNav = true;
    } else {
      dWait = sWait = false;
      hello();                                   // the Pi may be a new process: say who we are again
      if (screen == SC_ADM) ask |= Q_OPEN;
    }
  }
  if (pins && now - lastKey > 60000UL) { pins = 0; if (screen == SC_ADM) dTop = true; }
  if (toastUntil && (int32_t)(now - toastUntil) >= 0) { toastUntil = 0; dHdr = true; }
  if (now - lastHb >= 5000UL) { lastHb = now; Serial.println(F("HB")); }
}

void setup() {
  Serial.begin(BAUD);
  uint16_t id = tft.readID();
  if (id == 0 || id == 0xFFFF || id == 0xD3D3) id = 0x9341;
  tft.begin(id);
  tft.setRotation(1);
  tft.fillScreen(C_BG);
  CTF(0, 70, 320, 16, 2, C_TEXT, "Edge Home");
  CTF(0, 100, 320, 8, 1, C_DIM, "panel v2.0");
  CTF(0, 150, 320, 8, 1, C_DIM, "touch the screen now for the touch test");
  loadLevel();
  bool test = false;
  uint32_t until = millis() + 1500UL;
  while (millis() < until) { if (sample(P_START[level])) { test = true; break; } }
  hello();
  if (!loadCal()) { while (!runCal()) {} }   // first boot: calibrate
  if (test) startTest();
  else dAll = true;
}

void loop() {
  drain();
  pollTouch();
  tick();
  if (screen != SC_TEST) redraw();
  after();
}
