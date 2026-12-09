from django.db import migrations, models


# Two branches of this app's history each add Message.expires_at (this one
# and its twin, 0011_message_expires_at). A database may have run either one, or neither, so
# the column is added only when it isn't there yet; 0013 joins the branches.
def add_expires_at(apps, schema_editor):
    Message = apps.get_model('chats', 'Message')
    table = Message._meta.db_table
    with schema_editor.connection.cursor() as cursor:
        columns = {
            c.name
            for c in schema_editor.connection.introspection.get_table_description(cursor, table)
        }
    if 'expires_at' not in columns:
        # The model as this step sees it doesn't have the field yet.
        field = models.DateTimeField(blank=True, db_index=True, null=True)
        field.set_attributes_from_name('expires_at')
        field.model = Message
        schema_editor.add_field(Message, field)


class Migration(migrations.Migration):

    dependencies = [
        ('chats', '0011_message_albums'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField(
                    model_name='message',
                    name='expires_at',
                    field=models.DateTimeField(blank=True, db_index=True, null=True),
                ),
            ],
            database_operations=[
                migrations.RunPython(add_expires_at, migrations.RunPython.noop),
            ],
        ),
    ]
