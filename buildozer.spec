[app]

title = PULSE
package.name = pulse
package.domain = app.pulse
source.dir = .
source.include_exts = py,png,jpg,json
version = 1.0

# Kivy for the interface, numpy for the visuals, pyjnius for the Android media codec.
requirements = python3,kivy==2.3.0,numpy,pyjnius,android

orientation = portrait
fullscreen = 0
icon.filename = %(source.dir)s/icon.png

android.permissions = INTERNET, READ_EXTERNAL_STORAGE, WRITE_EXTERNAL_STORAGE
android.build_tools_version = 33.0.2
android.minapi = 24
android.archs = arm64-v8a
android.accept_sdk_license = True
android.allow_backup = True

[buildozer]
log_level = 2
warn_on_root = 1
