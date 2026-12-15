# Maintainer: GKPROEJECT
pkgname=avilon
pkgver=5.0
pkgrel=1
pkgdesc='Desktop game library for maps, guides, and resources'
arch=('any')
url='https://github.com/GKPROEJECT/Avilon'
license=('MIT')
depends=(
  'gst-plugins-good'
  'python'
  'python-gobject'
  'python-pillow'
  'python-pywebview'
  'tk'
  'webkit2gtk-4.1'
  'polkit'
)
optdepends=(
  'xdg-utils: abrir enlaces del navegador y registrar avilon:// en el escritorio'
)
source=(
  'Avilon_clean.py'
  'avilon_cloud.py'
  'avilon_auth.py'
  'avilon_link.py'
  'avilon_profile.py'
  'LICENSE'
  'README.md'
  'avilon'
  'avilon.desktop'
  'logo.ico'
  'logo.png'
)
sha256sums=('bb6fe7f4034847742b64e0490464dded053e8969e09a511773a23a67f6091a92'
            '472f7ca6e93af782920f26e3d7881b21b395762d889cba5c8dc9073532603cee'
            '32e20eb3a71299222722821ea200ddbba928ce81ca72ae1e3372b9b304cb1b3b'
            '40a3f1154cb7a06a7f07de20f32f30d5ef229690be3a13aaf8a9db6e742b4bef'
            '98562965f1b7da76b35f4f66494842ee851c179cd7d7c7a95e2ed888ceb5e6e8'
            '3972dc9744f6499f0f9b2dbf76696f2ae7ad8af9b23dde66d6af86c9dfb36986'
            '03520fe8d5e0b3d3739efd83efbaa67b5aeecb2196183bca635459d7529b1c62'
            '56ee0d262488f63f80dd14ee5fe67a92e0db28b70a8e73303ef18b6cdde4d926'
            '95fbe8919815dcb519855a7a14bbaeed8a02fd01089b2d044ab83d369023dbb5'
            '2f0ae7b7e4c22e8c3ac31449f7ea10770b922995f7689b4e9c3c4d89de86e89f'
            'd77a0329e301e39762b84c5385c37ce9b0cc19cf9b92f3bb66ca33bba31c680e')

package() {
  install -Dm644 Avilon_clean.py "$pkgdir/usr/lib/avilon/Avilon_clean.py"
  install -Dm644 avilon_cloud.py "$pkgdir/usr/lib/avilon/avilon_cloud.py"
  install -Dm644 avilon_auth.py "$pkgdir/usr/lib/avilon/avilon_auth.py"
  install -Dm644 avilon_link.py "$pkgdir/usr/lib/avilon/avilon_link.py"
  install -Dm644 avilon_profile.py "$pkgdir/usr/lib/avilon/avilon_profile.py"
  install -Dm644 logo.png "$pkgdir/usr/lib/avilon/logo.png"
  install -Dm644 logo.ico "$pkgdir/usr/lib/avilon/logo.ico"
  install -Dm755 avilon "$pkgdir/usr/bin/avilon"
  install -Dm644 avilon.desktop "$pkgdir/usr/share/applications/avilon.desktop"
  install -Dm644 LICENSE "$pkgdir/usr/share/licenses/$pkgname/LICENSE"
  install -Dm644 README.md "$pkgdir/usr/share/doc/$pkgname/README.md"
  install -d "$pkgdir/usr/share/pixmaps"
  python - "$pkgdir/usr/share/pixmaps/avilon.png" <<'PY'
from PIL import Image
import sys

with Image.open("logo.ico") as source:
    source.convert("RGBA").save(sys.argv[1], format="PNG")
PY
}
