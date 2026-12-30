// Classic JLCEDA / OSHWHub Practice Board: ESP32-WROOM-32E IoT Weather Station
// Peripherals: BME280 I2C Env Sensor + EC11 Rotary Encoder + Status LED + Li-Ion VBAT ADC Divider + Buzzer
#pragma once

// I2C Bus -> BME280 Temperature / Humidity / Pressure Sensor (auto 4.7kOhm pull-ups)
#define PIN_I2C_SDA        21
#define PIN_I2C_SCL        22

// EC11 Rotary Encoder (page switching)
#define PIN_ENC_A          32
#define PIN_ENC_B          33
#define PIN_ENC_SW         25

// Battery Voltage Monitor (100k/100k divider -> ADC1 safe with Wi-Fi)
#define PIN_VBAT_ADC       34

// User Status LED & Alarm Buzzer
#define PIN_STATUS_LED     14
#define PIN_BUZZER_CTRL    26
