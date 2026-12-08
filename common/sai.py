import json
import logging
import os
import pytest

from saichallenger.common.sai_client.sai_client import SaiClient
from saichallenger.common.sai_data import SaiObjType

class CommandProcessor:
    """
    Process SAI commands with object reference substitution.

    This class enables setup of scaled configurations by maintaining a registry
    of created objects and substituting object references (variables starting with '$')
    with actual OIDs or keys during command processing.

    Attributes:
        objects_registry: Dictionary mapping object names to their metadata
        sai: Reference to parent Sai instance
    """

    class SubstitutionError(RuntimeError):
        """Raised when object reference substitution fails."""
        pass

    def __init__(self, sai: 'Sai'):
        """
        Initialize CommandProcessor.

        Args:
            sai: Parent Sai instance for API calls
        """
        self.objects_registry = {}
        self.sai = sai

    def _substitute_from_object_registry(self, obj, *args, **kwargs):
        """
        Substitute a reference variable with its actual value from registry.

        Args:
            obj: Object reference (string starting with '$') or regular value
            *args: Optional default value as positional argument
            **kwargs: Optional default value as 'default' keyword argument

        Returns:
            Registry entry for the referenced object

        Raises:
            SubstitutionError: If object is not found in registry and no default provided
        """
        if isinstance(obj, str) and obj.startswith('$'):
            store_name = obj[1:]
            try:
                return self.objects_registry[store_name]
            except KeyError as e:
                try:
                    return args[0] if args else kwargs['default']
                except KeyError:
                    raise self.SubstitutionError from e
        else:
            raise self.SubstitutionError

    def substitute_command_from_object_registry(self, command):
        """
        Substitute all object references in a command with actual values.

        Processes command dictionary and replaces:
        - '$VARIABLE' references in keys with actual OIDs/keys
        - '$VARIABLE' references in attributes with actual values

        Args:
            command: Dictionary containing command with possible references

        Returns:
            New command dictionary with all references substituted
        """
        substituted_command = {}
        store_name = command.get("name")

        substituted_command['type'] = command.get(
            "type",
            self.objects_registry.get(store_name, dict(type=None))["type"]
        )
        substituted_command['key'] = command.get(
            "key",
            self.objects_registry.get(store_name, dict(key=None))["key"]
        )

        if substituted_command['key'] is None:
            substituted_command['key'] = command.get(
                "oid",
                self.objects_registry.get(store_name, dict(oid=None))["oid"]
            )

        # Substitute key
        key = substituted_command['key']
        if key is not None:
            substituted_key = key
            if isinstance(key, dict):
                substituted_key = {}
                for key_name, key_value in key.items():
                    try:
                        obj = self._substitute_from_object_registry(key_value)
                        substituted_key[key_name] = obj['oid'] if obj['oid'] is not None else obj['key']
                    except self.SubstitutionError:
                        substituted_key[key_name] = key_value
            elif isinstance(key, int):
                substituted_key = key
            substituted_command["key"] = substituted_key

        # Substitute attrs
        attributes = command.get("attributes", [])
        if attributes:
            substituted_command["attributes"] = []
            for attr in attributes:
                try:
                    obj = self._substitute_from_object_registry(attr)
                    substituted_key = obj['oid'] if obj['oid'] is not None else obj['key']
                except self.SubstitutionError:
                    substituted_key = attr
                substituted_command["attributes"].append(substituted_key)

        for key in set(command.keys()) - {"key", "attributes"}:
            substituted_command[key] = command[key]
        return substituted_command

    def process_command(self, command):
        """
        Process a single SAI command (create, set, get, or remove).

        Command examples:
            {
                "name": "vip1"
                "op" : "create",
                "type" : "SAI_OBJECT_TYPE_VIP_ENTRY",
                "key" : {
                    "switch_id" : "$SWITCH_ID",
                    "vip" : "192.168.0.1"
                },
                "attributes" : [ "SAI_VIP_ENTRY_ATTR_ACTION", "SAI_VIP_ENTRY_ACTION_ACCEPT" ]
            }

            {
                "name": "acl_grp"
                "op" : "create",
                "type" : "SAI_OBJECT_TYPE_DASH_ACL_GROUP",
                "attributes" : [ "SAI_DASH_ACL_GROUP_ATTR_IP_ADDR_FAMILY", "SAI_IP_ADDR_FAMILY_IPV4" ]
            },

        Args:
            command: Dictionary with 'name', 'op', 'type', and optional 'key'/'attributes'

        Returns:
            Created OID for 'create', attribute values for 'get', or operation status

        Raises:
            AssertionError: If command format is invalid or operation fails
        """
        store_name = command.get("name")
        assert store_name, f"Invalid command {command}. Entry name is undefined"

        operation = command.get("op")
        assert operation, f"Invalid command {command}. Operation type is undefined"

        if operation in ["set", "get", "remove"]:
            entry = self.objects_registry.get(store_name)
            assert entry, f"Failed to execute {command}. Unknown object {store_name}"

        command = self.substitute_command_from_object_registry(command)
        attrs = command.get("attributes", [])
        obj_key = command.get("key")

        obj_type = command.get("type")
        assert obj_type, f"Unknown object type for {command}"

        if obj_key is None:
            obj_id = obj_type
        elif isinstance(obj_key, dict):
            obj_key = json.dumps(obj_key)
            obj_id = obj_type + ":" + obj_key
        elif isinstance(obj_key, str) and obj_key.startswith("oid:0x"):
            obj_id = obj_key
        else:
            assert False, f"Failed to process: {obj_type}, {obj_key}, {operation}"

        if operation == "create":
            obj = self.sai.create(obj_id, attrs)
            self.objects_registry[store_name] = {
                "type": obj_type,
                **(dict(oid=obj, key=None) if obj_key is None else dict(oid=None, key=obj))
            }
            return obj

        elif operation == "remove":
            try:
                return self.sai.remove(obj_id)
            except Exception:
                logging.exception('SAI object removal failed', exc_info=True)
                raise
            finally:
                if store_name is not None:  # remove from the DB
                    del self.objects_registry[store_name]

        elif operation == "get":
            obj_type = self.sai.vid_to_type(obj_id)
            results = []
            for attr in attrs:
                attr_type = self.sai.get_obj_attr_type(obj_type, attr)
                status, data = self.sai.get_by_type(obj_id, attr, attr_type)
                assert status == "SAI_STATUS_SUCCESS", f"Failed to retrieve {attr}: {status}"
                results.append(data)
            return results

        elif operation == "set":
            return self.sai.set(obj_id, attrs)
        else:
            assert False, f"Unsupported operation: {operation}"


class Sai():
    """
    Main SAI interface class for interacting with SAI objects.

    Provides methods to create, remove, get, and set SAI objects and attributes.
    Handles metadata loading and command processing through CommandProcessor.
    """
    metadata = None

    def __init__(self, cfg):
        self.cfg = cfg.copy()
        self.command_processor = CommandProcessor(self)
        self.libsaivs = cfg.get("target") == "saivs"
        self.run_traffic = cfg["traffic"] and not self.libsaivs
        self.name = cfg.get("asic")
        self.target = cfg.get("target")
        self.sku = cfg.get("sku")
        self.asic_dir = cfg.get("asic_dir")
        self._switch_oid = None
        self.rec2vid = {}

        cfg["client"]["config"]["saivs"] = self.libsaivs
        self.sai_client = SaiClient.spawn(cfg["client"])

    @property
    def switch_oid(self):
        return self._switch_oid

    @switch_oid.setter
    def switch_oid(self, value):
        self.create_alias('SWITCH_ID', 'SAI_OBJECT_TYPE_SWITCH', value)
        self._switch_oid = value

    def process_commands(self, commands, cleanup=False):
        if cleanup:
            cleanup_commands = []
            for command in reversed(commands):
                if command['op'] == 'create':
                    cleanup_commands.append(
                        {
                            'name': command.get('name'),
                            'key': command.get('key'),
                            'op': 'remove'
                        }
                    )
            yield from map(self.command_processor.process_command, cleanup_commands)
        else:
            yield from map(self.command_processor.process_command, commands)

    def alloc_vid(self, obj_type):
        return self.sai_client.alloc_vid(obj_type)

    def cleanup(self):
        dut = self.cfg.get("dut", None)
        if dut:
            dut.cleanup()
        self.sai_client.cleanup()
        self.command_processor.objects_registry = {}
        self.rec2vid = {}

    def deinit(self):
        self.sai_client.deinit()

    def set_loglevel(self, sai_api, loglevel):
        return self.sai_client.set_loglevel(sai_api, loglevel)

    # CRUD
    def create(self, obj, attrs=[], do_assert=True):
        return self.sai_client.create(obj, attrs, do_assert)

    def remove(self, obj, do_assert=True):
        return self.sai_client.remove(obj, do_assert)

    def set(self, obj, attr, do_assert=True):
        assert len(attr) == 2, f"Failed to set {attr}. Only one attribute can be set at a time!"
        return self.sai_client.set(obj, attr, do_assert)

    def get(self, obj, attrs, do_assert=True):
        if len(attrs) == 1:
            obj_type = self.vid_to_type(obj)
            attr = attrs[0]
            attr_type = self.get_obj_attr_type(obj_type, attr)
            status, data = self.get_by_type(obj, attr, attr_type)
            if do_assert:
                assert status == "SAI_STATUS_SUCCESS", f"Failed to retrieve {attr}: {status}"
                return data
            return status, data

        return self.sai_client.get(obj, attrs, do_assert)

    # BULK
    def bulk_create(self, obj_type, keys, attrs, obj_count=0, do_assert=True):
        return self.sai_client.bulk_create(obj_type, keys, attrs, obj_count, do_assert)

    def bulk_remove(self, obj_type, keys, do_assert=True):
        return self.sai_client.bulk_remove(obj_type, keys, do_assert)

    def bulk_set(self, obj_type, keys, attrs, do_assert=True):
        return self.sai_client.bulk_set(obj_type, keys, attrs, do_assert)

    def bulk_get(self, obj_type, keys, attrs, do_assert=True):
        return self.sai_client.bulk_get(obj_type, keys, attrs, do_assert)

    # Stats
    def get_stats(self, obj, attrs, do_assert=True):
        return self.sai_client.get_stats(obj, attrs, do_assert)

    def clear_stats(self, obj, attrs, do_assert=True):
        return self.sai_client.clear_stats(obj, attrs, do_assert)
    
    # Manage flex counters
    def set_flex_counter_group(self, group_name, *, enable=True,
                          poll_interval=0, clear_on_read=False, do_assert=True):
        return self.sai_client.set_flex_counter_group(group_name=group_name, enable=enable, poll_interval=poll_interval, 
                                                 clear_on_read=clear_on_read, do_assert=do_assert)

    def del_flex_counter_group(self, group_name, do_assert=True):
        return self.sai_client.del_flex_counter_group(group_name, do_assert)

    def start_flex_counter_poll(self, group_name, oid, counters, do_assert=True):
        return self.sai_client.start_flex_counter_poll(group_name=group_name, oid=oid, counters=counters, do_assert=do_assert)

    def stop_flex_counter_poll(self, group_name, oid, do_assert=True):
        return self.sai_client.stop_flex_counter_poll(group_name=group_name, oid=oid, do_assert=do_assert)

    def clear_flex_counters(self):
        return self.sai_client.clear_flex_counters()
    
    # Manage counters from COUNTERS_DB
    def get_flex_counter(self, oid, counters, counter_table="COUNTERS"):
        return self.sai_client.get_flex_counter(oid, counters, counter_table)

    def del_flex_counter(self, oid, counter_table="COUNTERS"):
        return self.sai_client.del_flex_counter(oid, counter_table)

    def perform_warm_reboot(self, pre_tout=30, warm_tout=30, after_warm_tout=5):
        self.sai_client.pre_shutdown(tout=pre_tout)
        self.sai_client.warm_shutdown(tout=warm_tout)
        self.sai_client.verify_restore_after_warm_shutdown(tout=after_warm_tout)
    
    def get_availability(self, switch_oid, object_type, attrs=None, do_assert=True):
        return self.sai_client.get_availability(switch_oid, object_type, attrs, do_assert)

    # Flush FDB
    def flush_fdb_entries(self, obj, attrs=None):
        self.sai_client.flush_fdb_entries(obj, attrs)

    # Host interface
    def remote_iface_exists(self, iface):
        return self.sai_client.remote_iface_exists(iface)

    def remote_iface_is_up(self, iface):
        return self.sai_client.remote_iface_is_up(iface)

    def remote_iface_status_set(self, iface, status):
        return self.sai_client.remote_iface_status_set(iface, status)

    def remote_iface_agent_start(self, ifaces):
        return self.sai_client.remote_iface_agent_start(ifaces)

    def remote_iface_agent_stop(self):
        return self.sai_client.remote_iface_agent_stop()

    def vid_to_type(self, vid):
        return self.sai_client.vid_to_type(vid)

    @staticmethod
    def get_meta(obj_type=None):
        if Sai.metadata is None:
            try:
                with open('/etc/sai/sai.json', 'r') as f:
                    Sai.metadata = json.load(f)
            except IOError:
                return None

        if obj_type is None:
            return Sai.metadata

        if isinstance(obj_type, SaiObjType):
            obj_type = "SAI_OBJECT_TYPE_" + SaiObjType(obj_type).name
        else:
            assert isinstance(obj_type, str)
            assert obj_type.startswith("SAI_OBJECT_TYPE_")

        for item in Sai.metadata:
            if obj_type in item.values():
                return item
        return None

    @staticmethod
    def get_obj_attrs(sai_obj_type):
        meta = Sai.get_meta(sai_obj_type)
        if meta is None:
            return []
        return [(attr['name'], attr['properties']['type']) for attr in meta['attributes']]

    @staticmethod
    def get_obj_attr_type(sai_obj_type, sai_obj_attr):
        attrs = Sai.get_obj_attrs(sai_obj_type)
        for attr in attrs:
            if attr[0] == sai_obj_attr:
                return attr[1]
        return None

    def get_by_type(self, obj, attr, attr_type, do_assert=False):
        # TODO: Check how to map these types into the struct or list
        unsupported_types = [
                                "sai_port_eye_values_list_t", "sai_prbs_rx_state_t",
                                "sai_port_err_status_list_t", "sai_fabric_port_reachability_t",
                                "sai_port_lane_latch_status_list_t", "sai_latch_status_t",
                                "sai_port_frequency_offset_ppm_list_t", "sai_port_snr_list_t",
                                "sai_acl_chain_list_t", "sai_port_pam4_eye_values_list_t",
                                "sai_prbs_per_lane_rx_state_list_t", "sai_prbs_per_lane_bit_error_rate_list_t",
                                "sai_prbs_per_lane_rx_status_list_t", "sai_pointer_t", 
                                "sai_uint16_range_t", "sai_uint8_range_t", "sai_timespec_t",
                                "sai_fw_list_t", "sai_port_ilt_lane_training_status_list_t"
                            ]
        if attr_type == "sai_object_list_t":
            status, data = self.get(obj, [attr, "1:oid:0x0"], do_assert)
            if status == "SAI_STATUS_BUFFER_OVERFLOW":
                status, data = self.get(obj, [attr, self.make_list(data.uint32(), "oid:0x0")], do_assert)
        elif attr_type == "sai_s32_list_t" or attr_type == "sai_u32_list_t" or \
                attr_type == "sai_s16_list_t" or attr_type == "sai_u16_list_t" or\
                attr_type == "sai_s8_list_t" or attr_type == "sai_u8_list_t" or attr_type == "sai_vlan_list_t":
            status, data = self.get(obj, [attr, "1:0"], do_assert)
            if status == "SAI_STATUS_BUFFER_OVERFLOW":
                status, data = self.get(obj, [attr, self.make_list(data.uint32(), "0")], do_assert)
        elif attr_type == "sai_acl_capability_t":
            status, data = self.get(obj, [attr, self.make_acl_list(1)], do_assert)
            if status == "SAI_STATUS_BUFFER_OVERFLOW":
                # extract number of actions supported for the stage
                # e.g. ["SAI_SWITCH_ATTR_ACL_STAGE_EGRESS","true:51"] -> 51
                length = int(data.to_json()[1].split(":")[1])
                status, data = self.get(obj, [attr, self.make_acl_list(length)], do_assert)
        elif attr_type == "sai_acl_resource_list_t":
            status, data = self.get(obj, [attr, self.make_acl_resource_list(1)], do_assert)
            if status == "SAI_STATUS_BUFFER_OVERFLOW":
                # extract number of actions supported for the stage
                # e.g. ['SAI_SWITCH_ATTR_AVAILABLE_ACL_TABLE', '{"count":10,"list":null}'] -> 10
                length = json.loads(data.to_json()[1])["count"]
                status, data = self.get(obj, [attr, self.make_acl_resource_list(length)], do_assert)
        elif attr_type == "sai_map_list_t":
            status, data = self.get(obj, [attr, self.make_map_list(1)], do_assert)
            if status == "SAI_STATUS_BUFFER_OVERFLOW":
                length = json.loads(data.to_json()[1])["count"]
                status, data = self.get(obj, [attr, self.make_map_list(length)], do_assert)
        elif attr_type == "sai_qos_map_list_t":
            status, data = self.get(obj, [attr, self.make_qos_map_list(1)], do_assert)
            if status == "SAI_STATUS_BUFFER_OVERFLOW":
                length = json.loads(data.to_json()[1])["count"]
                status, data = self.get(obj, [attr, self.make_qos_map_list(length)], do_assert)
        elif attr_type == "sai_system_port_config_list_t":
            status, data = self.get(obj, [attr, self.make_system_port_config_list(1)], do_assert)
            if status == "SAI_STATUS_BUFFER_OVERFLOW":
                length = json.loads(data.to_json()[1])["count"]
                status, data = self.get(obj, [attr, self.make_system_port_config_list(length)], do_assert)
        elif attr_type == "sai_object_id_t":
            status, data = self.get(obj, [attr, "oid:0x0"], do_assert)
        elif attr_type == "bool":
            status, data = self.get(obj, [attr, "true"], do_assert)
        elif attr_type == "sai_mac_t":
            status, data = self.get(obj, [attr, "00:00:00:00:00:00"], do_assert)
        elif attr_type == "sai_ip_address_t":
            status, data = self.get(obj, [attr, "0.0.0.0"], do_assert)
        elif attr_type == "sai_ip4_t":
            status, data = self.get(obj, [attr, "0.0.0.0&mask:0.0.0.0"], do_assert)
        elif attr_type == "sai_ip6_t":
            status, data = self.get(obj, [attr, "::0.0.0.0&mask:0:0:0:0:0:0:0:0"], do_assert)
        elif attr_type == "sai_u32_range_t" or attr_type == "sai_s32_range_t":
            status, data = self.get(obj, [attr, "0,0"], do_assert)
        elif attr_type in unsupported_types:
            status, data = f"SAI-C internal failure. Unsupported type {attr_type}", None
        elif attr_type.startswith("sai_") or attr_type == "" or attr_type == "char":
            status, data = self.get(obj, [attr, ""], do_assert)
        else:
            assert False, f"Unsupported attribute type: get_by_type({obj}, {attr}, {attr_type})"
        return status, data

    def get_list(self, obj, attr, value):
        status, data = self.get(obj, [attr, "1:" + value], False)
        if status == "SAI_STATUS_BUFFER_OVERFLOW":
            in_data = self.make_list(data.uint32(), value)
            data = self.get(obj, [attr, in_data])
        else:
            assert status == 'SAI_STATUS_SUCCESS', f"get_list({obj}, {attr}, {value}) --> {status}"
            assert len(data.to_list()) <= 1, f"Unexpected {attr} value {data.to_list()} "

        return data.to_list()

    def get_object_key(self, obj_type=None):
        return self.sai_client.get_object_key(obj_type)

    def assert_status_success(self, status, skip_not_supported=True, skip_not_implemented=True):
        if skip_not_supported:
            if status == "SAI_STATUS_NOT_SUPPORTED" or status == "SAI_STATUS_ATTR_NOT_SUPPORTED_0":
                pytest.skip("not supported")

        if skip_not_implemented:
            if status == "SAI_STATUS_NOT_IMPLEMENTED" or status == "SAI_STATUS_ATTR_NOT_IMPLEMENTED_0":
                pytest.skip("not implemented")

        if status.startswith("SAI-C internal failure"):
            pytest.xfail(status)

        assert status == "SAI_STATUS_SUCCESS", f"Operation failed due to {status}"

    def str_to_u8list(self, value):
        encoded = value.encode("ascii")
        return f"{len(encoded)}:{','.join(str(byte) for byte in encoded)}"

    def make_list(self, length, elem):
        return "{}:".format(length) + (elem + ",") * (length - 1) + elem

    def make_acl_list(self, length):
        return f'false:{self.make_list(length, "0")}'

    def make_acl_resource_list(self, length):
        attr_value = {
            "count": length,
            "list": [{"avail_num": "", "bind_point": "", "stage": ""}] * length
        }
        return json.dumps(attr_value).replace(" ", "")

    def make_map_list(self, length):
        attr_value = {
            "count": length,
            "list": [{"key": 0, "value": 0}] * length
        }
        return json.dumps(attr_value).replace(" ", "")

    def make_qos_map_list(self, length):
        attr_value = {
            "count": length,
            "list": [{"key":
                      {"color":"SAI_PACKET_COLOR_GREEN","dot1p":0,"dscp":0,"fc":0,"mpls_exp":0,"pg":0,"prio":0,"qidx":0,"tc":0},
                      "value":
                      {"color":"SAI_PACKET_COLOR_GREEN","dot1p":0,"dscp":0,"fc":0,"mpls_exp":0,"pg":0,"prio":0,"qidx":0,"tc":0}
                    }] * length
        }
        return json.dumps(attr_value).replace(" ", "")

    def make_system_port_config_list(self, length):
        attr_value = {
            "count": length,
            "list": [{"port_id": "", "attached_switch_id": "", "attached_core_index": "",
                      "attached_core_port_index": "", "speed": "", "num_voq": ""}] * length
        }
        return json.dumps(attr_value).replace(" ", "")

    def create_alias(self, alias, obj_type, oid, key=None):
        '''
        Create new alias or update existing alias for a given oid or key.
        This alias can be used in data-driven configuration that
        should be applied by process_commands() API.
        '''
        self.command_processor.objects_registry[alias] = dict(type=obj_type, oid=oid, key=key)

    def remove_alias(self, alias):
        '''
        Remove alias.
        '''
        self.command_processor.objects_registry.pop(alias, None)

    def objects_discovery(self):
        '''
        This method discovers existing objects and
        creates the aliases as follows:
            DEFAULT_1Q_BRIDGE_ID
            DEFAULT_VLAN_ID
            DEFAULT_VIRTUAL_ROUTER_ID
            PORT_{idx}
            BRIDGE_PORT_{idx}
        '''
        dot1q_br_oid = self.get(self.switch_oid, ["SAI_SWITCH_ATTR_DEFAULT_1Q_BRIDGE_ID", "oid:0x0"]).oid()
        self.create_alias('DEFAULT_1Q_BRIDGE_ID', 'SAI_OBJECT_TYPE_BRIDGE', dot1q_br_oid)
        oid = self.get(self.switch_oid, ["SAI_SWITCH_ATTR_DEFAULT_VLAN_ID", "oid:0x0"]).oid()
        self.create_alias('DEFAULT_VLAN_ID', 'SAI_OBJECT_TYPE_VLAN', oid)
        oid = self.get(self.switch_oid, ["SAI_SWITCH_ATTR_DEFAULT_VIRTUAL_ROUTER_ID", "oid:0x0"]).oid()
        self.create_alias('DEFAULT_VIRTUAL_ROUTER_ID', 'SAI_OBJECT_TYPE_VIRTUAL_ROUTER', oid)

        port_num = self.get(self.switch_oid, ["SAI_SWITCH_ATTR_NUMBER_OF_ACTIVE_PORTS", ""]).uint32()
        if port_num > 0:
            port_oids = self.get(self.switch_oid,
                                 ["SAI_SWITCH_ATTR_PORT_LIST", self.make_list(port_num, "oid:0x0")]).oids()
            for idx, oid in enumerate(port_oids):
                self.create_alias(f"PORT_{idx}", 'SAI_OBJECT_TYPE_PORT', oid)
                status, data = self.get(oid, ["SAI_PORT_ATTR_TYPE"], False)
                if status == "SAI_STATUS_SUCCESS" and data.value() != "SAI_PORT_TYPE_LOGICAL":
                    continue
                status, data = self.get(oid, ["SAI_PORT_ATTR_HW_LANE_LIST"], False)
                if status != "SAI_STATUS_SUCCESS":
                    continue
                # Create port alias by lane
                self.create_alias(f"port{data.to_list()[0]}", 'SAI_OBJECT_TYPE_PORT', oid)

            status, data = self.get(dot1q_br_oid, ["SAI_BRIDGE_ATTR_PORT_LIST", "1:oid:0x0"], False)
            bport_num = data.uint32()
            assert (status == "SAI_STATUS_BUFFER_OVERFLOW")
            assert (bport_num > 0)

            dot1q_bp_oids = self.get(dot1q_br_oid,
                                     ["SAI_BRIDGE_ATTR_PORT_LIST", self.make_list(bport_num, "oid:0x0")]).oids()
            for idx, oid in enumerate(dot1q_bp_oids):
                self.create_alias(f"BRIDGE_PORT_{idx}", 'SAI_OBJECT_TYPE_BRIDGE_PORT', oid)

    def get_attr_by_name(self, name, attrs):
        for i in range(0, len(attrs), 2):
            if attrs[i] == name:
                return attrs[i + 1]
        return None

    def get_alias_by_key(self, obj_key):
        for key, value in self.command_processor.objects_registry.items():
            if (value["oid"] == obj_key or value["key"] == obj_key) and key[0].islower():
                return key
        return ""

    def get_key_by_alias(self, alias):
        return self.command_processor.objects_registry.get(alias)

    def create_rec_alias(self, obj_type, attrs, key=None):
        if obj_type == "SAI_OBJECT_TYPE_SWITCH":
            self.create_alias(f"switch", obj_type, key)
            # Discover objects implicitly created
            # during switch object creation
            self.objects_discovery()
        elif obj_type == "SAI_OBJECT_TYPE_PORT":
            lanes = self.get_attr_by_name("SAI_PORT_ATTR_HW_LANE_LIST", attrs).split(':')[1].split(',')
            # Create port alias by lane
            self.create_alias(f"port{lanes[0]}", obj_type, key)
        elif obj_type == "SAI_OBJECT_TYPE_VLAN":
            vlan_id = self.get_attr_by_name("SAI_VLAN_ATTR_VLAN_ID", attrs)
            self.create_alias(f"vlan{vlan_id}", obj_type, key)
        elif obj_type == "SAI_OBJECT_TYPE_LAG_MEMBER":
            port_oid = self.get_attr_by_name("SAI_LAG_MEMBER_ATTR_PORT_ID", attrs)
            port_alias = self.get_alias_by_key(port_oid)
            self.create_alias(f"lag_mbr_{port_alias}", obj_type, key)
        elif obj_type == "SAI_OBJECT_TYPE_ROUTER_INTERFACE":
            port_oid = self.get_attr_by_name("SAI_ROUTER_INTERFACE_ATTR_PORT_ID", attrs)
            if port_oid:
                port_alias = self.get_alias_by_key(port_oid)
                self.create_alias(f"rif_{port_alias}", obj_type, key)
            else:
                vlan_oid = self.get_attr_by_name("SAI_ROUTER_INTERFACE_ATTR_VLAN_ID", attrs)
                if vlan_oid:
                    vlan_alias = self.get_alias_by_key(vlan_oid)
                    self.create_alias(f"rif_vlan{vlan_alias}", obj_type, key)
        elif obj_type == "SAI_OBJECT_TYPE_ROUTE_ENTRY":
            nh_oid = self.get_attr_by_name("SAI_ROUTE_ENTRY_ATTR_NEXT_HOP_ID", attrs)
            if nh_oid and nh_oid != "oid:0x0":
                nh_type = self.vid_to_type(nh_oid)
                if nh_type == "SAI_OBJECT_TYPE_ROUTER_INTERFACE":
                    # Directly connected route
                    rif_alias = self.get_alias_by_key(nh_oid)
                    self.create_alias(f"route_{rif_alias}", obj_type, oid=None, key=key)

    def remove_rec_alias(self, obj_key):
        self.remove_alias(self.get_alias_by_key(obj_key))

    def _process_create_command(self, rec):
        """Process single object creation command ('c')."""
        attrs = []
        if len(rec) > 2:
            for attr in rec[2:]:
                attrs += attr.split('=')

        # Update OIDs in the attributes
        for idx in range(1, len(attrs), 2):
            if "oid:" in attrs[idx]:
                attrs[idx] = self.rec2vid[attrs[idx]]

        obj_key = self.__update_key(rec[0], rec[1])
        status, key = self.create(obj_key, attrs, False)
        if status != "SAI_STATUS_SUCCESS":
            return status

        if "{" not in key:
            key_list = rec[1].split(":", 1)
            self.rec2vid[key_list[1]] = key

        obj_type = obj_key.split(":")[0]
        self.create_rec_alias(obj_type, attrs, key)
        return status

    def _process_bulk_create_command(self, record):
        """Process bulk object creation command ('C')."""
        # record = [["action", "sai-object-type"], ["key", "attr1", "attr2"], ..., [key-n", "attr1", "attr2"]]
        bulk_keys = []
        bulk_attrs = []
        for idx, entry in enumerate(record[1:]):
            # New bulk entry
            attrs = []
            for attr in entry[1:]:
                attrs += attr.split('=')

            # Update OIDs in the attributes
            for i in range(1, len(attrs), 2):
                if "oid:" in attrs[i] and attrs[i] != "oid:0x0":
                    attrs[i] = self.rec2vid[attrs[i]]

            # Convert into "sai-object-type:key"
            key = record[0][1] + ":" + record[idx + 1][0]
            # Update OIDs in the key
            key = self.__update_key(record[0][0], key)
            # Convert into ["sai-object-type", "key"]
            if ":" in key:
                key = key.split(":", 1)[1]

            if type(key) is dict or key.startswith("{"):
                key = json.loads(key)
            bulk_keys.append(key)
            bulk_attrs.append(attrs)

        if type(key) is dict or key.startswith("{"):
            self.bulk_create(record[0][1], bulk_keys, bulk_attrs)
        else:
            _, new_keys, _ = self.bulk_create(record[0][1], None, bulk_attrs, len(record)-1)
            for idx in range(0, len(new_keys)):
                if "oid:" in new_keys[idx]:
                    self.rec2vid[record[idx + 1][0]] = new_keys[idx]

        for idx in range(len(bulk_keys)):
            self.create_rec_alias(record[0][1], bulk_attrs[idx], bulk_keys[idx])

    def _process_set_command(self, rec):
        """Process single attribute set command ('s')."""
        data = rec[2].split('=')
        if "oid:" in data[1]:
            data[1] = self.rec2vid[data[1]]

        self.set(self.__update_key(rec[0], rec[1]), data)

    def _process_bulk_set_command(self, record):
        """Process bulk attribute set command ('S')."""
        # record = [["action", "sai-object-type"], ["key", "attr"], ..., [key-n", "attr"]]
        bulk_keys = []
        bulk_attrs = []
        for idx, entry in enumerate(record[1:]):
            attr = entry[1].split('=')
            if "oid:" in attr[1] and attr[1] != "oid:0x0":
                attr[1] = self.rec2vid[attr[1]]

            # Convert into "sai-object-type:key"
            key = record[0][1] + ":" + record[idx + 1][0]
            # Update OIDs in the key
            key = self.__update_key(record[0][0], key)
            # Convert into ["sai-object-type", "key"]
            if ":" in key:
                key = key.split(":", 1)[1]

            if key.startswith("{"):
                key = json.loads(key)
            bulk_keys.append(key)
            bulk_attrs.append(attr)

        self.bulk_set(record[0][1], bulk_keys, bulk_attrs)

    def _process_remove_command(self, rec):
        """Process single object removal command ('r')."""
        obj_key = self.__update_key(rec[0], rec[1])
        self.remove(obj_key)
        self.remove_rec_alias(obj_key)

    def _process_bulk_remove_command(self, record):
        """Process bulk object removal command ('R')."""
        # record = [["action", "sai-object-type"], ["key"], ..., [key-n"]]
        bulk_keys = []
        for idx, entry in enumerate(record[1:]):
            # Convert into "sai-object-type:key"
            key = record[0][1] + ":" + record[idx + 1][0]
            # Update OIDs in the key
            key = self.__update_key(record[0][0], key)
            # Convert into ["sai-object-type", "key"]
            if ":" in key:
                key = key.split(":", 1)[1]

            if key.startswith("{"):
                key = json.loads(key)
            bulk_keys.append(key)

        self.bulk_remove(record[0][1], bulk_keys)
        for key in bulk_keys:
            self.remove_rec_alias(key)

    def _process_get_command(self, rec, oids):
        """Process single attribute get command ('g')."""
        attrs = []
        if len(rec) > 2:
            for attr in rec[2:]:
                attrs += attr.split('=')

        status, data = self.get(self.__update_key(rec[0], rec[1]), attrs, False)
        if status == "SAI_STATUS_SUCCESS":
            jdata = data.to_json()
            for idx in range(1, len(jdata), 2):
                if ":oid:" in jdata[idx]:
                    oids += data.oids(idx)
                elif "oid:" in jdata[idx]:
                    oids.append(data.oid(idx))
        return status

    def _process_bulk_get_command(self, record, oids):
        """Process bulk attribute get command ('B')."""
        # record = [["B", "sai-object-type"], ["key", "attr=value", ...], ...]
        bulk_keys = []
        bulk_attrs = []
        for idx, entry in enumerate(record[1:]):
            attrs = []
            for attr in entry[1:]:
                attrs += attr.split("=")

            key = record[0][1] + ":" + entry[0]
            key = self.__update_key(record[0][0], key)
            if ":" in key:
                key = key.split(":", 1)[1]
            if key.startswith("{"):
                key = json.loads(key)

            bulk_keys.append(key)
            bulk_attrs.append(attrs)

        _, statuses, data = self.bulk_get(
            record[0][1], bulk_keys, bulk_attrs, False)

        for obj_status, data in zip(statuses, data):
            if obj_status != "SAI_STATUS_SUCCESS" or data is None:
                continue
            jdata = data.to_json()
            for attr_idx in range(1, len(jdata), 2):
                if ":oid:" in jdata[attr_idx]:
                    oids += data.oids(attr_idx)
                elif "oid:" in jdata[attr_idx]:
                    oids.append(data.oid(attr_idx))

    def _process_get_response_command(self, rec, oids):
        """Process expected get response command ('G')."""
        attrs = []
        for attr in rec[2:]:
            attrs += attr.split('=')

        G_oids = []
        for idx in range(1, len(attrs), 2):
            G_output = attrs[idx]

            if ":oid:" in G_output:
                start_idx = G_output.find(":") + 1
                G_oids += G_output[start_idx:].split(",")
            elif "oid:" in G_output:
                G_oids.append(G_output)

        assert len(oids) == len(G_oids), f"Expected data {oids}. Actual data {G_oids}"

        for idx, oid in enumerate(G_oids):
            self.rec2vid[oid] = oids[idx]
        oids.clear()

    def _process_bulk_get_response_command(self, record, oids):
        """Process bulk get response ('G' line with || groups)."""
        G_oids = []
        for entry in record[1:]:
            attrs = []
            for attr in entry[1:]:
                if attr:
                    attrs += attr.split("=")
            for idx in range(1, len(attrs), 2):
                G_output = attrs[idx]
                if ":oid:" in G_output:
                    start_idx = G_output.find(":") + 1
                    G_oids += G_output[start_idx:].split(",")
                elif "oid:" in G_output:
                    G_oids.append(G_output)
        assert len(oids) == len(G_oids), f"Expected data {oids}. Actual data {G_oids}"
        for idx, oid in enumerate(G_oids):
            self.rec2vid[oid] = oids[idx]
        oids.clear()

    def _process_expected_failure_command(self, rec, status):
        """Process expected failure command ('E')."""
        assert status in [rec[1], "SAI_STATUS_SUCCESS"], \
            f"Expected fail reason is {rec[1]}. Actual fail reason is {status}"

    def apply_rec(self, fname):
        # Since it's expected that sairedis.rec file contains a full configuration,
        # before we start, we must flush both RPC backend (Redis or Thrift server) and NPU state.
        self.cleanup()

        oids = []
        status = None
        records = self.__parse_rec(fname)
        for cnt, record in records.items():
            print("#{}: {}".format(cnt, record))
            rec = record[0]
            if rec[1] and not rec[1].startswith("SAI_"):
                print("Ignored line {}: {}".format(cnt, rec))
                continue

            if rec[0] == 'c':
                status = self._process_create_command(rec)
            elif rec[0] == 'C':
                self._process_bulk_create_command(record)
            elif rec[0] == 's':
                self._process_set_command(rec)
            elif rec[0] == 'S':
                self._process_bulk_set_command(record)
            elif rec[0] == 'r':
                self._process_remove_command(rec)
            elif rec[0] == 'R':
                self._process_bulk_remove_command(record)
            elif rec[0] == 'g':
                status = self._process_get_command(rec, oids)
            elif rec[0] == 'B':
                status = self._process_bulk_get_command(record, oids)
            elif rec[0] == 'G':
                if len(record) > 1:
                    self._process_bulk_get_response_command(record, oids)
                else:
                    self._process_get_response_command(rec, oids)
            elif rec[0] == 'E':
                self._process_expected_failure_command(rec, status)
            else:
                print("Ignored line {}: {}".format(cnt, rec))

        print("Current SAI objects: {}".format(self.rec2vid))

    def __update_oid_key(self, action, key):
        key_list = key.split(":", 1)
        vid = key_list[1]

        if action == "c" or action == "C":
            # Return object's type in "SAI_OBJECT_TYPE_XXXX" format
            return key_list[0]
        elif action == "g" or action == "s" or action == "S" or action == "B":
            vid = self.rec2vid[key_list[1]]
        elif action == "r" or action == "R":
            vid = self.rec2vid.pop(key_list[1])

        return key_list[0] + ":" + vid

    def __update_entry_key_oids(self, key):
        oids = []
        new_key = key
        key_list = key.split("\"")
        for k in key_list:
            if "oid:" in k:
                oids.append(k)
        for oid in oids:
            new_oid = self.rec2vid[oid]
            new_key = new_key.replace(oid, new_oid)
        return new_key

    def __update_key(self, action, key):
        if "{" in key:
            return self.__update_entry_key_oids(key)
        else:
            return self.__update_oid_key(action, key)

    def __parse_rec(self, fname):
        '''
        Non-bulk entry format:
        data|action|sai-object-type:key|attr1|attr2

        Will be converted into:
        [["action", "sai-object-type:key", "attr1", "attr2"]]

        Bulk entry format:
        data|action|sai-object-type||key1|attr1|attr2||...||key-n|attr1|attr2

        Will be converted into:
        [["action", "sai-object-type"], ["key", "attr1", "attr2"], ..., [key-n", "attr1", "attr2"]]
        '''
        cnt = 0
        rec = {}
        fp = open(fname, 'r')
        for line in fp:
            data = []
            cnt += 1
            bulk_tokens = line.strip().split("||")
            for idx, token in enumerate(bulk_tokens):
                tokens = token.strip().split("|")
                if idx == 0:
                    tokens = tokens[1:]
                data.append(tokens)
            rec[cnt] = data #if len(data) > 1 else data[0]
        return rec
