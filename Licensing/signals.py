import logging

from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import License

logger = logging.getLogger(__name__)


@receiver(post_save, sender=License)
def log_license_change(sender, instance, created, **kwargs):
    """Log licence creation. The licence key is never written to logs."""
    if created:
        logger.info('Licence created: id=%s business=%s plan=%s', instance.pk, instance.business_id, instance.plan)
