"""Üretim sunucusunun ayarları. Proje klasöründe ``gunicorn server:app`` komutu bu dosyayı kendiliğinden okur."""

bind = "127.0.0.1:8000"  # dışarıya HTTPS'i sağlayan ters proxy açılır
# Giriş sınırı sayaçları bellektedir ve işlemler arasında paylaşılmaz: tek işlem, çok iş parçacığı.
workers = 1
threads = 8
control_socket_disable = True  # çalışırken işlem sayısını değiştirebilen yönetim soketi açılmaz


def on_starting(server):
    """Create or upgrade the database once, before the worker starts."""
    from hesap.db import ensure_database_schema

    ensure_database_schema(create=True)
