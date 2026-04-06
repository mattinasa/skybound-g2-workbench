import subprocess

import xml.etree.ElementTree as ET

import random, logging, os

logging.basicConfig(level=logging.INFO)

class EdgeRemove:
    def __init__(self):
        pass

    def _open_log(self, out_dir: str, name: str):
        os.makedirs(out_dir, exist_ok=True)
        return open(os.path.join(out_dir, name), "w", encoding="utf-8")    

    def remove_edge_or_lane(
        self, net_file_path, edge_name, remove_lane=False, lane_index=None, out_dir="./runs"
    ):
        tree = ET.parse(net_file_path)
        root = tree.getroot()

        edges = []
        for edge in root.findall("edge"):
            if edge.get("name") == edge_name:
                edges.append(edge)

        if not edges:
            warning = f"No edge found with the name '{edge_name}'."
            return warning

        # If multiple edges match, ask the user to choose one
        # if len(edges) > 1:
        #     print(f"Multiple edges found with the name '{edge_name}':")
        #     for i, edge in enumerate(edges):
        #         print(
        #             f"{i}: ID = {edge.get('id')}, From = {edge.get('from')}, To = {edge.get('to')}"
        #         )
        #     number = random.randint(0, len(edges) - 1)

        #     choice = int(number)

        #     edge_to_remove = edges[choice]
        # else:
        edge_to_remove = edges[0]

        if remove_lane and lane_index is not None:
            # Remove the specified lane from the edge
            lanes = edge_to_remove.findall("lane")
            if lane_index < len(lanes):
                edge_to_remove.remove(lanes[lane_index])
                result = f"Removed lane {lane_index} from edge '{edge_name}' with ID '{edge_to_remove.get('id')}'."
                return result

            else:
                result = f"Lane index {lane_index} is out of range for edge '{edge_name}' with ID '{edge_to_remove.get('id')}'."
                return result
        else:
            # Remove the entire edge
            # root.remove(edge_to_remove)
            # print(
            #     f"netconvert -s {net_file_path} --remove-edges.explicit {edge_to_remove.get('id')} -o {net_file_path}"
            # )
            with self._open_log(out_dir, net_file_path + "_netconvert.log") as logf:
                subprocess.call(
                    [
                        "netconvert",
                        "-s",
                        net_file_path,
                        "--remove-edges.explicit",
                        edge_to_remove.get("id"),
                        "-o",
                        net_file_path,
                    ],
                    stdout=logf,
                    stderr=logf,
                )
                result = f"Removed edge '{edge_name}' with ID '{edge_to_remove.get('id')}'."
                return result

        # Write the modified XML back to the file
        # tree.write(net_file_path, encoding='utf-8', xml_declaration=True)
        # print(f"Updated net file saved as '{net_file_path}'.")
