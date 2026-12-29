"""telas, programas e itens

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-29 11:52:47.007614
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

import app.db.base

revision = '0002'
down_revision = '0001'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table('programs',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=120), nullable=False),
    sa.Column('presenter', sa.String(length=200), nullable=False),
    sa.Column('description', sa.String(length=300), nullable=False),
    sa.Column('image_id', sa.Integer(), nullable=True),
    sa.Column('scene_uuid', sa.String(length=80), nullable=False),
    sa.Column('scene_name', sa.String(length=300), nullable=False),
    sa.Column('slots', sa.JSON(), nullable=False),
    sa.Column('is_default', sa.Boolean(), nullable=False),
    sa.Column('in_schedule', sa.Boolean(), nullable=False),
    sa.Column('news', sa.Boolean(), nullable=False),
    sa.Column('sponsors', sa.Boolean(), nullable=False),
    sa.Column('edition', sa.Integer(), nullable=True),
    sa.Column('edition_day', sa.Date(), nullable=True),
    sa.Column('active', sa.Boolean(), nullable=False),
    sa.Column('created_by', sa.String(length=64), nullable=False),
    sa.Column('created_at', app.db.base.UTCDateTime(), nullable=False),
    sa.Column('updated_at', app.db.base.UTCDateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_programs')),
    sqlite_autoincrement=True
    )
    with op.batch_alter_table('programs', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_programs_name'), ['name'], unique=True)

    op.create_table('screens',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=120), nullable=False),
    sa.Column('url', sa.String(length=1000), nullable=False),
    sa.Column('width', sa.Integer(), nullable=False),
    sa.Column('height', sa.Integer(), nullable=False),
    sa.Column('fps', sa.Integer(), nullable=False),
    sa.Column('transparent', sa.Boolean(), nullable=False),
    sa.Column('sound', sa.Boolean(), nullable=False),
    sa.Column('restart', sa.Boolean(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.Column('texts', sa.JSON(), nullable=False),
    sa.Column('program_id', sa.Integer(), nullable=True),
    sa.Column('source_uuid', sa.String(length=80), nullable=False),
    sa.Column('created_by', sa.String(length=64), nullable=False),
    sa.Column('created_at', app.db.base.UTCDateTime(), nullable=False),
    sa.Column('updated_at', app.db.base.UTCDateTime(), nullable=False),
    sa.ForeignKeyConstraint(['program_id'], ['programs.id'], name=op.f('fk_screens_program_id_programs'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_screens')),
    sqlite_autoincrement=True
    )
    with op.batch_alter_table('screens', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_screens_name'), ['name'], unique=True)

    op.create_table('items',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('program_id', sa.Integer(), nullable=True),
    sa.Column('list_name', sa.String(length=60), nullable=False),
    sa.Column('title', sa.String(length=200), nullable=False),
    sa.Column('subtitle', sa.String(length=200), nullable=False),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('price', sa.String(length=40), nullable=False),
    sa.Column('group_name', sa.String(length=200), nullable=False),
    sa.Column('contact', sa.String(length=200), nullable=False),
    sa.Column('image_id', sa.Integer(), nullable=True),
    sa.Column('starts_on', sa.Date(), nullable=True),
    sa.Column('ends_on', sa.Date(), nullable=True),
    sa.Column('highlight', sa.Boolean(), nullable=False),
    sa.Column('position', sa.Integer(), nullable=False),
    sa.Column('active', sa.Boolean(), nullable=False),
    sa.Column('created_by', sa.String(length=64), nullable=False),
    sa.Column('created_at', app.db.base.UTCDateTime(), nullable=False),
    sa.Column('updated_at', app.db.base.UTCDateTime(), nullable=False),
    sa.ForeignKeyConstraint(['program_id'], ['programs.id'], name=op.f('fk_items_program_id_programs'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_items')),
    sqlite_autoincrement=True
    )
    with op.batch_alter_table('items', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_items_list_name'), ['list_name'], unique=False)
        batch_op.create_index(batch_op.f('ix_items_program_id'), ['program_id'], unique=False)

    op.create_table('screen_versions',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('screen_id', sa.Integer(), nullable=False),
    sa.Column('number', sa.Integer(), nullable=False),
    sa.Column('note', sa.String(length=300), nullable=False),
    sa.Column('created_by', sa.String(length=64), nullable=False),
    sa.Column('created_at', app.db.base.UTCDateTime(), nullable=False),
    sa.ForeignKeyConstraint(['screen_id'], ['screens.id'], name=op.f('fk_screen_versions_screen_id_screens'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_screen_versions'))
    )
    with op.batch_alter_table('screen_versions', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_screen_versions_screen_id'), ['screen_id'], unique=False)

    with op.batch_alter_table('sponsors', schema=None) as batch_op:
        batch_op.add_column(sa.Column('level', sa.String(length=20), server_default='apoio', nullable=False))
        batch_op.add_column(sa.Column('on_card', sa.Boolean(), server_default='1', nullable=False))
        batch_op.add_column(sa.Column('on_full', sa.Boolean(), server_default='1', nullable=False))
        batch_op.add_column(sa.Column('program_ids', sa.JSON(), server_default='[]', nullable=False))
        batch_op.add_column(sa.Column('gap_min', sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table('sponsors', schema=None) as batch_op:
        batch_op.drop_column('gap_min')
        batch_op.drop_column('program_ids')
        batch_op.drop_column('on_full')
        batch_op.drop_column('on_card')
        batch_op.drop_column('level')

    with op.batch_alter_table('screen_versions', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_screen_versions_screen_id'))

    op.drop_table('screen_versions')
    with op.batch_alter_table('items', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_items_program_id'))
        batch_op.drop_index(batch_op.f('ix_items_list_name'))

    op.drop_table('items')
    with op.batch_alter_table('screens', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_screens_name'))

    op.drop_table('screens')
    with op.batch_alter_table('programs', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_programs_name'))

    op.drop_table('programs')
