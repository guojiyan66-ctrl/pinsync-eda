// Case 1: Clean wired-edition firmware matching examples/case1_lx_player_esp32/project.eprj3
#pragma once
#include <stdint.h>

constexpr uint8_t SD_CS = 5;
constexpr uint8_t SD_SCK = 18;
constexpr uint8_t SD_MOSI = 23;
constexpr uint8_t SD_MISO = 19;

constexpr uint8_t OLED_SDA = 21;
constexpr uint8_t OLED_SCL = 22;

#define I2S_DOUT 26
#define I2S_BCLK 27
#define I2S_LRC  14

#define ENC_A    32
#define ENC_B    33
#define ENC_SW   25
