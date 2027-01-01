from django.core.files.storage import Storage
from django.conf import settings
from django.utils.deconstruct import deconstructible


@deconstructible
class ImageKitStorage(Storage):
    """ImageKit-backed storage with a lazily-created client.

    Product's ImageFields instantiate this at class-definition time
    (shop/models.py), so building the ImageKit client in __init__ made
    merely importing the models -- `manage.py check`, tests, a fresh
    clone -- crash whenever IMAGEKIT_PRIVATE_KEY was unset. The client
    is only built on the first actual upload now; reading .url/exists/
    size (the paths every page render takes) never needs the key.
    """

    def __init__(self):
        self._client = None

    @property
    def client(self):
        if self._client is None:
            if not getattr(settings, 'IMAGEKIT_PRIVATE_KEY', None):
                raise RuntimeError(
                    'IMAGEKIT_PRIVATE_KEY is not configured -- cannot upload to ImageKit.'
                )
            from imagekitio import ImageKit
            self._client = ImageKit(private_key=settings.IMAGEKIT_PRIVATE_KEY)
        return self._client

    def _save(self, name, content):
        response = self.client.files.upload(
            file=content.read(),
            file_name=name,
            folder="/angan-baari",
        )
        return response.url

    def url(self, name):
        return name

    def exists(self, name):
        return False

    def size(self, name):
        return 0
