# Frozen screens (0.2.0): the wall screen binding, its trigger state, and the action cause.
# Every new column has a database default, so an older image can still insert rows after a
# rollback.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("unifi_screens", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="enrollment",
            name="wallscreen_id",
            field=models.CharField(blank=True, db_default="", default="", max_length=64),
        ),
        migrations.AddField(
            model_name="enrollment",
            name="frozen",
            field=models.JSONField(db_default={}, default=dict),
        ),
        migrations.AddField(
            model_name="action",
            name="cause",
            field=models.CharField(db_default="ladder", default="ladder", max_length=20),
        ),
        migrations.AddField(
            model_name="action",
            name="connect_id",
            field=models.CharField(blank=True, db_default="", default="", max_length=64),
        ),
        migrations.AddConstraint(
            model_name="enrollment",
            constraint=models.UniqueConstraint(condition=~models.Q(wallscreen_id=""), fields=["wallscreen_id"],
                                               name="us_enr_one_link_per_wallscreen"),
        ),
        migrations.AddIndex(
            model_name="action",
            index=models.Index(fields=["cause", "created_at"], name="us_action_cause_at"),
        ),
    ]
