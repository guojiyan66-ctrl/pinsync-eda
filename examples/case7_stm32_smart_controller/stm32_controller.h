/**
 * Case 7: STM32F103C8T6 Smart Climate & Relay Controller (JLCEDA Practice Board)
 *
 * Stress-tests PinSync-EDA's upgraded multi-MCU & dual-I2C synthesis suite:
 * - STM32F103C8T6 (LQFP-48, LCSC C8734) minimum system + 10kOhm NRST RC + 4P SWD debug header
 * - Dual-I2C shared bus: BME280 environmental sensor + SSD1306 OLED 4P display + auto 4.7kOhm pull-ups
 * - NPN S8050 low-side transistor relay driver (PA8)
 * - Active-high status indicator LED (PC13)
 */
#pragma once

// Shared I2C1 bus: BME280 sensor + SSD1306 OLED display
#define I2C_SCL_PIN     PB6
#define I2C_SDA_PIN     PB7

// Relay coil control (auto-synthesized as NPN S8050 low-side transistor driver)
#define RELAY_CTRL_PIN  PA8

// Board status indicator LED
#define STATUS_LED_PIN  PC13
