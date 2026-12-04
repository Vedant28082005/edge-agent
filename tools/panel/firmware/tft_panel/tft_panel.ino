// Edge Home touch panel v1: Arduino Uno + 2.4" MCUFRIEND TFT shield (ILI9341, 320x240).
//
// The Uno owns the screen and the touch handling. A small service on the Raspberry Pi (USB serial, 115200 baud)
// sends state and receives the user's actions. The Uno holds no secrets and talks to no network.
//
// Libraries: Adafruit GFX, MCUFRIEND_kbv, Adafruit TouchScreen.
//
// Screens: Home (device tiles, 6 per page), Scenes, System, and a Touch test (touch the screen during the
// splash, or tap "Touch test" on the System screen).
//
// Serial protocol, one line per message ('\n' terminated, at most 47 characters).
//   Pi -> Uno
//     PING                      -> the Uno answers PONG (the Pi sends it every ~5 s; 15 s of silence = "no link")
//     T hh:mm                   clock
//     DN n g                    device count n (max 12) and list generation g (0..255)
//     D i t s r name            device i. t: L light, O outlet, F fan, C cover, S sensor, K lock, X other
//                               s: 1 on / online, 0 off, u offline or unknown.  r: 1 = hold 1 s to confirm
//     V i text                  value text for device i (up to 6 characters, for example 27.4C); empty clears it
//     SN n / S i name           scene count (max 6) / scene i
//     Y l v s p                 system status: llm, vlm, speech (1 ok, 0 down, 2 unknown), p = pending nodes
//     TOAST text                short message in the header for 2.5 s (up to 16 characters)
//   Uno -> Pi
//     HELLO panel1 v1           at boot, followed by SYNC
//     SYNC                      "send me everything" (at boot and whenever the link comes back)
//     HB                        heartbeat every 5 s
//     A T i g                   the user toggled device i (g = the list generation the Uno was showing)
//     A S i g                   the user ran scene i
//     TST rx ry z x y           only in the touch test: raw readings and mapped position
//   The Pi must ignore an action whose generation g is not the current one, and send a fresh list.
//   An unknown state is never shown as a stale value: when the link drops, every device shows OFFLINE.

#include <Adafruit_GFX.h>
#include <MCUFRIEND_kbv.h>
#include <TouchScreen.h>
#include <EEPROM.h>

#define BAUD 115200

// ---- touch wiring and calibration (values from the working bridge sketch; use the touch test to check them) ----
#define TOUCH_SET_B 0   // set to 1 if touch does nothing: uses the swapped pin set from the diagnostic
#if TOUCH_SET_B
const int XP = 7, XM = A1, YP = A2, YM = 6;
#else
const int XP = 6, XM = A2, YP = A1, YM = 7;
#endif
// Calibration is measured on the device (2 crosshairs) and kept in EEPROM. raw.y is the horizontal axis, raw.x the vertical one.
int16_t cXa = 0, cYa = 0, cXb = 1023, cYb = 1023;   // raw values at the top-left and bottom-right crosshairs
#define CAL_MAGIC 0xED6E
#define CAL_ADDR 0
#define MINPRESSURE 10
#define MAXPRESSURE 1000
TouchScreen ts(XP, YP, XM, YM, 300);
MCUFRIEND_kbv tft;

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

// ---- state (kept small: the Uno has 2 KB of RAM) ----
#define MAXDEV 12
#define MAXSCN 6
#define NAMELEN 11
struct Dev { char name[NAMELEN + 1]; char t, s, r; char v[7]; };
Dev dev[MAXDEV];
uint8_t nDev = 0;
char scn[MAXSCN][NAMELEN + 1];
uint8_t nScn = 0;
uint8_t gen = 0;
uint8_t sLLM = 2, sVLM = 2, sSTT = 2, sPend = 0;     // 0 down, 1 ok, 2 unknown
char clk[6] = "--:--";
char toast[17];
uint32_t toastUntil = 0;
uint32_t lastRx = 0, lastHb = 0, lastChk = 0, testUntil = 0;
bool linkOk = false;

enum { SC_DEV, SC_SCN, SC_SYS, SC_TEST };
uint8_t screen = SC_DEV, page = 0;
bool dAll = true, dHdr = false, dNav = false, dBody = false;
uint16_t dTiles = 0;

// ---- strings kept in flash ----
const char T_LIGHT[] PROGMEM = "LIGHT";
const char T_OUTLET[] PROGMEM = "OUTLET";
const char T_FAN[] PROGMEM = "FAN";
const char T_COVER[] PROGMEM = "COVER";
const char T_SENSOR[] PROGMEM = "SENSOR";
const char T_LOCK[] PROGMEM = "LOCK";
const char T_DEVICE[] PROGMEM = "DEVICE";
const char S_ON[] PROGMEM = "ON";
const char S_OFF[] PROGMEM = "OFF";
const char S_OFFL[] PROGMEM = "OFFLINE";
const char N_HOME[] PROGMEM = "Home";
const char N_SCN[] PROGMEM = "Scenes";
const char N_SYS[] PROGMEM = "System";

// ---- drawing helpers ----
void txt(int16_t x, int16_t y, uint8_t sz, uint16_t fg, const char* s, bool prog) {
  tft.setTextSize(sz);
  tft.setTextColor(fg);
  tft.setCursor(x, y);
  if (prog) tft.print((const __FlashStringHelper*)s); else tft.print(s);
}
void ctxt(int16_t x, int16_t y, int16_t w, int16_t h, uint8_t sz, uint16_t fg, const char* s, bool prog) {
  int16_t n = prog ? strlen_P(s) : strlen(s);
  txt(x + (w - n * 6 * sz) / 2, y + (h - 8 * sz) / 2, sz, fg, s, prog);
}
#define TXF(x, y, sz, fg, str) txt(x, y, sz, fg, (const char*)F(str), true)
#define CTF(x, y, w, h, sz, fg, str) ctxt(x, y, w, h, sz, fg, (const char*)F(str), true)

const char* typeName(char t) {
  switch (t) {
    case 'L': return T_LIGHT;
    case 'O': return T_OUTLET;
    case 'F': return T_FAN;
    case 'C': return T_COVER;
    case 'S': return T_SENSOR;
    case 'K': return T_LOCK;
  }
  return T_DEVICE;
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
  if (toastUntil) txt(6, 4, 2, C_WARN, toast, false);
  else TXF(6, 4, 2, C_TEXT, "Edge Home");
  tft.fillCircle(214, 12, 5, linkOk ? C_OK : C_BAD);
  txt(232, 4, 2, C_DIM, clk, false);
}

uint8_t pageCount() { return nDev > 6 ? (nDev + 5) / 6 : 1; }

void drawNav() {
  for (uint8_t t = 0; t < 3; t++) {
    int16_t x = t * 107;
    int16_t w = (t == 2) ? 106 : 107;
    tft.fillRect(x, 204, w, 36, t == screen ? C_ACC : C_PANEL);
    tft.drawFastVLine(x, 204, 36, C_BG);
    const char* lab = t == 0 ? N_HOME : (t == 1 ? N_SCN : N_SYS);
    bool sub = (t == 0 && pageCount() > 1);
    ctxt(x, sub ? 207 : 204, w, sub ? 22 : 36, 2, C_TEXT, lab, true);
    if (sub) {
      char b[6];
      snprintf(b, sizeof b, "%u/%u", page + 1, pageCount());
      ctxt(x, 225, w, 10, 1, C_TEXT, b, false);
    }
    if (t == 2 && sPend > 0) {
      char b[3];
      snprintf(b, sizeof b, "%u", sPend > 9 ? 9 : sPend);
      tft.fillCircle(x + 92, 214, 8, C_WARN);
      ctxt(x + 84, 206, 16, 16, 1, C_BG, b, false);
    }
  }
}

void drawTile(uint8_t slot, bool pressed) {
  int16_t x = 5 + (slot % 3) * 105, y = 28 + (slot / 3) * 88;
  uint8_t i = page * 6 + slot;
  if (i >= nDev) { tft.fillRect(x, y, 100, 82, C_BG); return; }
  Dev& d = dev[i];
  bool known = (d.s == '0' || d.s == '1');
  uint16_t fill = d.s == '1' ? C_ON : (d.s == '0' ? C_OFF : C_OFFL);
  if (pressed) fill = C_PRESS;
  tft.fillRoundRect(x, y, 100, 82, 8, fill);
  txt(x + 8, y + 8, 1, known ? C_TEXT : C_DIM, typeName(d.t), true);
  if (d.r == '1') TXF(x + 66, y + 8, 1, C_WARN, "HOLD");
  char nm[9];
  strncpy(nm, d.name, 8);
  nm[8] = 0;
  txt(x + 8, y + 26, 2, known ? C_TEXT : C_DIM, nm, false);
  if (!known) txt(x + 8, y + 54, 2, C_DIM, S_OFFL, true);
  else if (d.v[0]) txt(x + 8, y + 54, 2, C_TEXT, d.v, false);
  else txt(x + 8, y + 54, 2, C_TEXT, d.s == '1' ? S_ON : S_OFF, true);
}

void drawSceneBtn(uint8_t slot, bool pressed) {
  int16_t x = 5 + (slot % 3) * 105, y = 28 + (slot / 3) * 88;
  if (slot >= nScn) { tft.fillRect(x, y, 100, 82, C_BG); return; }
  tft.fillRoundRect(x, y, 100, 82, 8, pressed ? C_PRESS : C_ACC);
  char nm[9];
  strncpy(nm, scn[slot], 8);
  nm[8] = 0;
  ctxt(x, y, 100, 82, 2, C_TEXT, nm, false);
}

void sysRow(int16_t y, const char* label, uint8_t st, const char* text, bool textProg) {
  tft.fillRect(0, y - 4, 320, 28, C_BG);
  txt(12, y, 2, C_TEXT, label, true);
  uint16_t col = st == 1 ? C_OK : (st == 0 ? C_BAD : (st == 3 ? C_WARN : C_OFF));
  tft.fillRoundRect(228, y - 4, 82, 24, 6, col);
  ctxt(228, y - 4, 82, 24, 2, st == 3 || st == 1 ? C_BG : C_TEXT, text, textProg);
}
const char L_LLM[] PROGMEM = "Brain (LLM)";
const char L_VLM[] PROGMEM = "Vision (VLM)";
const char L_STT[] PROGMEM = "Speech (STT)";
const char L_PEND[] PROGMEM = "Pending nodes";
const char L_LINK[] PROGMEM = "Pi link";
const char V_OK[] PROGMEM = "OK";
const char V_DOWN[] PROGMEM = "DOWN";
const char V_UNK[] PROGMEM = "--";
const char V_LOST[] PROGMEM = "LOST";

void sysStatus(int16_t y, const char* label, uint8_t v) {
  sysRow(y, label, v == 1 ? 1 : (v == 0 ? 0 : 2), v == 1 ? V_OK : (v == 0 ? V_DOWN : V_UNK), true);
}

void drawBody() {
  tft.fillRect(0, 26, 320, 176, C_BG);
  if (screen == SC_DEV) {
    if (nDev == 0) {
      if (linkOk) CTF(0, 100, 320, 16, 2, C_DIM, "No devices");
      else CTF(0, 100, 320, 16, 2, C_DIM, "Waiting for Pi...");
    } else {
      for (uint8_t s = 0; s < 6; s++) drawTile(s, false);
    }
  } else if (screen == SC_SCN) {
    if (nScn == 0) CTF(0, 100, 320, 16, 2, C_DIM, "No scenes");
    else for (uint8_t s = 0; s < 6; s++) drawSceneBtn(s, false);
  } else if (screen == SC_SYS) {
    sysStatus(34, L_LLM, sLLM);
    sysStatus(62, L_VLM, sVLM);
    sysStatus(90, L_STT, sSTT);
    char b[4];
    snprintf(b, sizeof b, "%u", sPend);
    sysRow(118, L_PEND, sPend ? 3 : 1, b, false);
    sysRow(146, L_LINK, linkOk ? 1 : 0, linkOk ? V_OK : V_LOST, true);
    tft.fillRoundRect(8, 172, 150, 26, 6, C_OFF);
    CTF(8, 172, 150, 26, 2, C_TEXT, "Calibrate");
    tft.fillRoundRect(162, 172, 150, 26, 6, C_OFF);
    CTF(162, 172, 150, 26, 2, C_TEXT, "Touch test");
    TXF(280, 190, 1, C_DIM, "v1");
  }
}

void redraw() {
  if (dAll) { tft.fillScreen(C_BG); dHdr = dNav = dBody = true; dTiles = 0; dAll = false; }
  if (dHdr) { drawHeader(); dHdr = false; }
  if (dNav) { drawNav(); dNav = false; }
  if (dBody) { drawBody(); dBody = false; dTiles = 0; }
  else if (dTiles) {
    for (uint8_t s = 0; s < 6; s++) if (dTiles & (1 << s)) drawTile(s, false);
    dTiles = 0;
  }
}

void markTile(uint8_t i) {
  if (screen == SC_DEV && i / 6 == page) dTiles |= (1 << (i % 6));
}

// ---- touch ----
TSPoint rawP;
int16_t tx = 0, ty = 0;

bool readTouch() {
  rawP = ts.getPoint();
  pinMode(XM, OUTPUT);               // give the shared pins back to the LCD
  pinMode(YP, OUTPUT);
  static uint32_t dbg = 0;
  if (rawP.z > 0 && millis() - dbg > 150) {   // raw readings for debugging, ignored by the Pi
    dbg = millis();
    Serial.print(F("RAW ")); Serial.print(rawP.x); Serial.print(' ');
    Serial.print(rawP.y); Serial.print(' '); Serial.println(rawP.z);
  }
  if (rawP.z < MINPRESSURE || rawP.z > MAXPRESSURE) return false;
  if (rawP.x < 20 || rawP.x > 1000 || rawP.y < 20 || rawP.y > 1000) return false;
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
bool rawDown() {   // a valid press, no mapping
  TSPoint p = ts.getPoint();
  pinMode(XM, OUTPUT); pinMode(YP, OUTPUT);
  rawP = p;
  return p.z >= MINPRESSURE && p.z <= MAXPRESSURE && p.x > 20 && p.x < 1000 && p.y > 20 && p.y < 1000;
}
void crosshair(int16_t x, int16_t y) {
  tft.fillScreen(C_BG);
  tft.drawFastHLine(x - 10, y, 21, C_TEXT);
  tft.drawFastVLine(x, y - 10, 21, C_TEXT);
  tft.drawCircle(x, y, 6, C_WARN);
  CTF(0, 100, 320, 16, 2, C_TEXT, "Press the cross");
  CTF(0, 124, 320, 8, 1, C_DIM, "hold the fingertip still");
}
bool calPoint(int16_t cx, int16_t cy, int16_t& ox, int16_t& oy) {
  crosshair(cx, cy);
  uint32_t quiet = millis();
  while (millis() - quiet < 300) if (rawDown()) quiet = millis();   // wait for release
  long sx = 0, sy = 0; uint8_t n = 0; uint32_t t0 = millis();
  while (n < 12) {
    if ((int32_t)(millis() - t0) > 20000L) return false;
    if (rawDown()) { sx += rawP.x; sy += rawP.y; n++; delay(15); }
  }
  ox = sx / n; oy = sy / n;
  quiet = millis();
  while (millis() - quiet < 300) if (rawDown()) quiet = millis();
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

#define ID_NONE 255
#define ID_TILE 10
#define ID_SCN 20
#define ID_SYSTEST 30
#define ID_TESTEXIT 31
#define ID_TESTCLR 32
#define ID_SYSCAL 33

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
  if (y >= 204) { uint8_t t = x / 107; return t > 2 ? 2 : t; }       // tabs: ids 0..2
  if (screen == SC_DEV) {
    uint8_t s = gridSlot(x, y);
    if (s != 255 && page * 6 + s < nDev) return ID_TILE + s;
  } else if (screen == SC_SCN) {
    uint8_t s = gridSlot(x, y);
    if (s != 255 && s < nScn) return ID_SCN + s;
  } else if (screen == SC_SYS) {
    if (y >= 172 && y < 198) { if (x >= 8 && x < 158) return ID_SYSCAL; if (x >= 162 && x < 312) return ID_SYSTEST; }
  }
  return ID_NONE;
}

bool isHold(uint8_t id) {
  return screen == SC_DEV && id >= ID_TILE && id < ID_TILE + 6 && dev[page * 6 + id - ID_TILE].r == '1';
}

void act(char kind, uint8_t idx) {
  if (!linkOk) { toastP(F("No link")); return; }
  Serial.print(F("A "));
  Serial.print(kind);
  Serial.print(' ');
  Serial.print(idx);
  Serial.print(' ');
  Serial.println(gen);
  toastP(kind == 'S' ? F("Running scene") : F("Sending..."));
}

void drawTestHdr() {
  tft.fillRect(0, 0, 320, 24, C_PANEL);
  TXF(6, 4, 2, C_TEXT, "Touch test");
  tft.fillRoundRect(250, 2, 64, 20, 4, C_BAD);
  CTF(250, 2, 64, 20, 2, C_TEXT, "EXIT");
}
void drawTestBody() {
  tft.fillRect(0, 26, 320, 214, C_BG);
  TXF(8, 30, 1, C_DIM, "Touch anywhere: a dot marks the mapped point");
  tft.fillRoundRect(4, 212, 100, 24, 4, C_OFF);
  CTF(4, 212, 100, 24, 2, C_TEXT, "CLEAR");
}
void startTest() {
  screen = SC_TEST;
  testUntil = millis() + 90000UL;
  tft.fillScreen(C_BG);
  drawTestHdr();
  drawTestBody();
}
void testTick(bool pressed) {
  static uint32_t last = 0;
  uint32_t now = millis();
  if ((int32_t)(now - testUntil) >= 0) { screen = SC_SYS; dAll = true; return; }
  if (!pressed || now - last < 80) return;
  last = now;
  char b[20];
  tft.fillRect(8, 44, 210, 40, C_BG);
  snprintf(b, sizeof b, "RAW %d %d %d", (int)rawP.x, (int)rawP.y, (int)rawP.z);
  txt(8, 44, 2, C_TEXT, b, false);
  snprintf(b, sizeof b, "MAP %d %d", (int)tx, (int)ty);
  txt(8, 66, 2, C_OK, b, false);
  if (ty > 26) tft.fillCircle(tx, ty, 3, C_WARN);
  Serial.print(F("TST "));
  Serial.print(rawP.x); Serial.print(' ');
  Serial.print(rawP.y); Serial.print(' ');
  Serial.print(rawP.z); Serial.print(' ');
  Serial.print(tx); Serial.print(' ');
  Serial.println(ty);
}

void onDown(uint8_t id) {
  if (id >= ID_TILE && id < ID_TILE + 6) { drawTile(id - ID_TILE, true); if (isHold(id)) toastP(F("Hold to confirm")); }
  else if (id >= ID_SCN && id < ID_SCN + 6) drawSceneBtn(id - ID_SCN, true);
}
void onUp(uint8_t id) {
  if (id >= ID_TILE && id < ID_TILE + 6) drawTile(id - ID_TILE, false);
  else if (id >= ID_SCN && id < ID_SCN + 6) drawSceneBtn(id - ID_SCN, false);
}
void goScreen(uint8_t s) { screen = s; page = 0; dAll = true; }
void onTap(uint8_t id) {
  if (id <= 2) {
    if (id == screen) {
      if (screen == SC_DEV && nDev > 6) { page = (page + 1) % pageCount(); dBody = true; dNav = true; }
    } else goScreen(id);
  }
  else if (id >= ID_TILE && id < ID_TILE + 6) act('T', page * 6 + id - ID_TILE);
  else if (id >= ID_SCN && id < ID_SCN + 6) act('S', id - ID_SCN);
  else if (id == ID_SYSTEST) startTest();
  else if (id == ID_SYSCAL) { runCal(); dAll = true; }
  else if (id == ID_TESTEXIT) { screen = SC_SYS; dAll = true; }
  else if (id == ID_TESTCLR) drawTestBody();
}
void onHold(uint8_t id) {
  if (id >= ID_TILE && id < ID_TILE + 6) act('T', page * 6 + id - ID_TILE);
}

enum { T_IDLE, T_DOWN };
uint8_t tstate = T_IDLE, downId = ID_NONE, pc = 0;
bool held = false;
int16_t px = 0, py = 0;
uint32_t downAt = 0, lastSeen = 0;

void pollTouch() {
  uint32_t now = millis();
  bool press = readTouch();
  if (screen == SC_TEST) testTick(press);
  if (press) {
    lastSeen = now;
    if (tstate == T_IDLE) {
      if (++pc >= 1) {                         // the panel gives z=0 on some reads, so do not demand two in a row
        tstate = T_DOWN; downId = hit(tx, ty); downAt = now; held = false; px = tx; py = ty;
        onDown(downId);
      }
    } else {
      px = tx; py = ty;
      if (!held && downId != ID_NONE && isHold(downId) && now - downAt >= 1000UL) { held = true; onHold(downId); }
    }
  } else if (tstate == T_IDLE) {
    pc = 0;
  } else if (now - lastSeen > 160) {
    tstate = T_IDLE; pc = 0;
    uint8_t id = hit(px, py);
    onUp(downId);
    if (!held && downId != ID_NONE && id == downId) {
      if (isHold(downId)) toastP(F("Hold to confirm"));
      else onTap(id);
    }
  }
}

// ---- serial protocol ----
#define LINEMAX 48
char lineBuf[LINEMAX];
uint8_t lineLen = 0;
#define IS(x) (!strcmp_P(cmd, PSTR(x)))

long argN() { char* t = strtok(NULL, " "); return t ? atol(t) : 0; }

void handle(char* s) {
  char* cmd = strtok(s, " ");
  if (!cmd) return;
  lastRx = millis();
  if (!lastRx) lastRx = 1;
  if (IS("PING")) { Serial.println(F("PONG")); return; }
  if (IS("T")) {
    char* a = strtok(NULL, " ");
    if (a && strlen(a) == 5 && strcmp(a, clk)) { strcpy(clk, a); dHdr = true; }
  } else if (IS("DN")) {
    uint8_t n = argN();
    uint8_t g = argN();
    if (n > MAXDEV) n = MAXDEV;
    for (uint8_t i = n; i < MAXDEV; i++) memset(&dev[i], 0, sizeof(Dev));
    if (n != nDev) {
      nDev = n;
      if (page >= pageCount()) page = 0;
      dBody = true; dNav = true;
    }
    gen = g;
  } else if (IS("D")) {
    uint8_t i = argN();
    char* t = strtok(NULL, " ");
    char* st = strtok(NULL, " ");
    char* r = strtok(NULL, " ");
    char* nm = strtok(NULL, "");
    if (i >= nDev || !t || !st || !r) return;
    Dev n;
    memset(&n, 0, sizeof n);
    n.t = t[0]; n.s = st[0]; n.r = r[0];
    if (nm) strncpy(n.name, nm, NAMELEN);
    memcpy(n.v, dev[i].v, sizeof n.v);
    if (memcmp(&n, &dev[i], sizeof n)) { dev[i] = n; markTile(i); }
  } else if (IS("V")) {
    uint8_t i = argN();
    char* v = strtok(NULL, " ");
    if (i >= nDev) return;
    char nv[7];
    memset(nv, 0, sizeof nv);
    if (v) strncpy(nv, v, 6);
    if (memcmp(nv, dev[i].v, sizeof nv)) { memcpy(dev[i].v, nv, sizeof nv); markTile(i); }
  } else if (IS("SN")) {
    uint8_t n = argN();
    if (n > MAXSCN) n = MAXSCN;
    for (uint8_t i = n; i < MAXSCN; i++) scn[i][0] = 0;
    if (n != nScn) { nScn = n; if (screen == SC_SCN) dBody = true; }
  } else if (IS("S")) {
    uint8_t i = argN();
    char* nm = strtok(NULL, "");
    if (i >= nScn || !nm) return;
    if (strncmp(scn[i], nm, NAMELEN)) { strncpy(scn[i], nm, NAMELEN); scn[i][NAMELEN] = 0; if (screen == SC_SCN) dBody = true; }
  } else if (IS("Y")) {
    uint8_t a = argN(), b = argN(), c = argN(), d = argN();
    if (a != sLLM || b != sVLM || c != sSTT || d != sPend) {
      sLLM = a; sVLM = b; sSTT = c;
      if (d != sPend) dNav = true;
      sPend = d;
      if (screen == SC_SYS) dBody = true;
    }
  } else if (IS("TOAST")) {
    char* m = strtok(NULL, "");
    if (m) toastS(m);
  }
}

void feed(uint8_t c) {
  if (c == '\r') return;
  if (c == '\n') {
    lineBuf[lineLen] = 0;
    if (lineLen) handle(lineBuf);
    lineLen = 0;
  } else if (lineLen < LINEMAX - 1) {
    lineBuf[lineLen++] = c;
  }
}

// ---- housekeeping: link supervision, toast expiry, heartbeat ----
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
      for (uint8_t i = 0; i < MAXDEV; i++) { dev[i].s = 'u'; dev[i].v[0] = 0; }
      sLLM = sVLM = sSTT = 2;
      dBody = true;
    } else {
      Serial.println(F("SYNC"));
    }
  }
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
  CTF(0, 100, 320, 8, 1, C_DIM, "panel v1");
  CTF(0, 150, 320, 8, 1, C_DIM, "touch the screen now for the touch test");
  bool test = false;
  uint32_t until = millis() + 1500UL;
  while (millis() < until) { if (readTouch()) { test = true; break; } }
  Serial.println(F("HELLO panel1 v1"));
  Serial.println(F("SYNC"));
  if (!loadCal()) { while (!runCal()) {} }   // first boot: calibrate
  if (test) startTest();
  else dAll = true;
}

void loop() {
  while (Serial.available()) feed(Serial.read());
  pollTouch();
  tick();
  if (screen != SC_TEST) redraw();
}
