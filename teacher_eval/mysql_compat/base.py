from functools import cached_property

from django.db.backends.mysql.base import DatabaseWrapper as MySQLDatabaseWrapper
from django.db.backends.mysql.features import DatabaseFeatures as MySQLDatabaseFeatures


class DatabaseFeatures(MySQLDatabaseFeatures):
    @cached_property
    def minimum_database_version(self):
        return (10, 4)

    @cached_property
    def can_return_columns_from_insert(self):
        # MariaDB 10.4 (XAMPP default) does not support INSERT ... RETURNING.
        return False

    can_return_rows_from_bulk_insert = False


class DatabaseWrapper(MySQLDatabaseWrapper):
    features_class = DatabaseFeatures

    def check_database_version_supported(self):
        # Local compatibility override for XAMPP MariaDB versions below Django's
        # official minimum. Use only for development.
        return
